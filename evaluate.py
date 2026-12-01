"""批量处理上海交通大学教学信息服务网的学生评价。"""

import argparse
import base64
from dataclasses import dataclass
from html import unescape
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from dotenv import dotenv_values
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright
from requests import RequestException

from auth.login import LoginError, _2FA_METHODS, login
from auth.session_manager import SessionManager

ORIGIN = "https://i.sjtu.edu.cn"
EVALUATION_URL = (
    f"{ORIGIN}/xspjgl/xspj_cxXspjIndex.html"
    "?doType=details&gnmkdm=N401605&layout=default"
)
GRID = "#tempGrid"
ROWS = f"{GRID} tr.jqgrow"
FORM_LOAD = "/xspjgl/xspj_cxXspjDisplay.html"
SUBMIT_PATH = "/xspjgl/xspj_tjXspj.html"
SUBMISSION_VALIDATIONS = {
    "/xspjgl/xspj_cxSftjKcwjdc.html": "课程问卷检查",
    "/xspjgl/xspj_cxSftf.html": "评分重复检查",
    "/xspjgl/xspj_cxInsjjg.html": "提交状态检查",
    "/xspjgl/xspj_cxInmfzb.html": "满分比例检查",
    "/xspjgl/xspj_cxInmffz.html": "满分分组检查",
    "/jw/controller/service-aicp/api/v1/zfChat/sensitiveWordCheck": "评语检查",
}
SUBMIT = "#btn_xspj_tj"
RADIOS = "input[type=radio][name]:enabled"
NEXT = "#next_pager:not(.ui-state-disabled)"
MODAL_OK = "#btn_ok:visible, .modal:visible button:text-is('确定'), .modal:visible button:text-is('确认')"
SCORES = {
    "非常满意": 5, "很满意": 5, "完全同意": 5, "非常同意": 5, "很同意": 5,
    "非常认同": 5, "完全认同": 5, "很认同": 5, "认同": 4, "比较认同": 4,
    "一般认同": 3, "基本认同": 3, "不认同": 2, "不太认同": 2,
    "非常不认同": 1, "完全不认同": 1,
    "完全符合": 5, "非常符合": 5, "优秀": 5, "优": 5, "很好": 5,
    "非常好": 5, "很符合": 5, "最满意": 5, "最高": 5, "总是": 5,
    "满意": 4, "同意": 4, "符合": 4, "良好": 4, "良": 4, "好": 4,
    "经常": 4, "比较满意": 4, "比较同意": 4, "比较符合": 4,
    "一般": 3, "中等": 3, "中": 3, "基本满意": 3, "基本符合": 3, "有时": 3,
    "不满意": 2, "不同意": 2, "不符合": 2, "及格": 2, "较差": 2, "很少": 2,
    "非常不满意": 1, "很不满意": 1, "完全不同意": 1, "非常不同意": 1,
    "完全不符合": 1, "不及格": 1, "差": 1, "很差": 1, "从不": 1,
}


class EvaluationError(RuntimeError):
    pass


class SubmissionRejected(EvaluationError):
    def __init__(self, reason, site_message):
        super().__init__(reason)
        self.site_message = site_message


@dataclass(frozen=True)
class EvaluationRow:
    dom_id: str
    section: str
    teacher_token: str
    course: str
    teacher_name: str
    template: str
    status: str
    withdrawn: bool

    @property
    def key(self):
        return self.section, self.course, self.teacher_name, self.template


def credentials(user_key, password_key):
    logging.getLogger("dotenv.main").setLevel(logging.ERROR)
    values = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    # 明确指定键时，只查找该键。
    pairs = [(user_key, password_key)] if user_key or password_key else [
        ("JACCOUNT_USERNAME", "JACCOUNT_PASSWORD"),
        ("JACCOUNT_USER", "JACCOUNT_PASS"),
        ("JACCOUNT_USER", "JACCOUNT_PASSWORD"),
        ("SJTU_USERNAME", "SJTU_PASSWORD"),
        ("SJTU_USER", "SJTU_PASS"),
        ("USERNAME", "PASSWORD"),
        ("USER", "PASSWORD"),
        ("USER", "PASS"),
    ]
    for source in (values, os.environ):
        for user, password in pairs:
            if source.get(user) and source.get(password):
                return source[user], source[password]
    raise EvaluationError("找不到账号和密码，请用 --user-key 和 --password-key 指定变量名。")


def authenticate(context, username, password, manual_captcha=False):
    def captcha(image):
        tab = context.new_page()
        try:
            tab.goto("data:image/jpeg;base64," + base64.b64encode(image).decode("ascii"))
            print("请查看浏览器中显示的 jAccount 验证码。", flush=True)
            return input("验证码 > ").strip()
        finally:
            tab.close()

    callbacks = {
        "select_method": lambda: _2FA_METHODS.get(
            input("二次验证渠道（1 交我办，2 邮箱，3 短信）> ").strip(), (None, "")
        )[0],
        "get_code": lambda: input("二次验证码（输入 r 重发）> ").strip(),
        "show_message": print,
    }
    with login(username, password, callbacks, entry_url=f"{ORIGIN}/jaccountlogin",
               captcha_cb=captcha if manual_captcha else None) as session:
        SessionManager(session).sync_to_playwright(context)


def score(option, with_values):
    # 评分题的分数可能在 data 属性或选项文本里。通用 value 可能只是选项 ID。
    label = re.sub(r"\s+", "", option["label"]).strip("：:。")
    numeric = re.fullmatch(r"(\d+(?:\.\d+)?)(?:分|星|[%％](以下|以上)?)?", label)
    if numeric:
        value = float(numeric[1])
        if numeric[2]:
            direction = -math.inf if numeric[2] == "以下" else math.inf
            return math.nextafter(value, direction)
        return value
    if label in SCORES:
        return SCORES[label]
    for value in [option["score"], option["value"] if with_values else None]:
        if value and re.fullmatch(r"\d+(?:\.\d+)?", value):
            return float(value)
    return None


def highest(options, with_values):
    strongly_agree = [
        index for index, option in enumerate(options)
        if re.sub(r"\s+", "", option["label"]).strip("：:。") == "非常认同"
    ]
    if len(strongly_agree) == 1:
        return strongly_agree[0]
    values = {option["value"] for option in options}
    with_values = with_values and values in (
        {"1", "2", "3", "4", "5"}, {"0", "1", "2", "3", "4"},
    )
    ranks = [score(option, with_values) for option in options]
    if len(ranks) < 2 or None in ranks:
        raise EvaluationError("有题目的评分档位无法识别。")
    top = max(ranks)
    if ranks.count(top) != 1:
        raise EvaluationError("有题目的最高评分档位无法唯一识别。")
    return ranks.index(top)


def visible(scope, selector):
    return scope.locator(selector).filter(visible=True)


def fill_evaluation(frame):
    button = visible(frame, SUBMIT)
    if button.count() != 1:
        raise EvaluationError("无法唯一识别评教表单的提交按钮。")

    form = button.locator("xpath=ancestor::form[1]")
    scope = form if form.count() and form.locator(RADIOS).count() else frame
    fields = scope.locator(RADIOS)
    option_details = """el => ({
        name: el.name,
        label: (el.labels?.[0]?.innerText || el.closest('label')?.innerText ||
                el.parentElement.innerText || el.getAttribute('aria-label') || '').trim(),
        score: el.dataset.score || el.getAttribute('data-pjf') || el.getAttribute('pjf'),
        value: el.getAttribute('value'),
        rating: el.classList.contains('radio-pjf'),
        visible: !!(el.getClientRects().length || el.labels?.[0]?.getClientRects().length)
    })"""
    options = [field.evaluate(option_details) for field in fields.all()]
    groups = {}
    for index, option in enumerate(options):
        if option["visible"]:
            groups.setdefault(option["name"], []).append((index, option))
    if not groups:
        raise EvaluationError("当前表单没有可识别的评分题。")

    choices = []
    for group in groups.values():
        indices, answers = zip(*group)
        rated = all(option["rating"] for option in answers)
        choices.append(indices[highest(answers, rated)])
    for index in choices:
        option = fields.nth(index)
        if option.is_visible():
            option.check()
        else:
            option.evaluate("el => el.labels[0].click()")
        if not option.is_checked():
            raise EvaluationError("评分选项未生效，已停止。")

    comments = visible(scope, "textarea:enabled:not([readonly]), "
                       ".input-xspj input[type=text]:enabled:not([readonly]), "
                       "input[type=text][required]:enabled:not([readonly])")
    for field in comments.all():
        field.fill("无")

    return len(choices)


def evaluation_response(response, path):
    url = urlsplit(response.url)
    return url.hostname == "i.sjtu.edu.cn" and url.path == path and response.request.method == "POST"


def grid_state(page):
    state = page.evaluate("""() => {
        const grid = document.querySelector('#tempGrid');
        if (!grid?.grid || !grid.p) return null;
        const rows = [];
        for (const tr of grid.querySelectorAll('tr.jqgrow')) {
            const data = jQuery(grid).getRow(tr.id);
            rows.push([tr.id, String(data.jxb_id ?? ''), String(data.jgh_id ?? ''),
                       String(data.kch_id ?? ''), String(data.jzgmc ?? ''),
                       String(data.pjmbmcb_id ?? ''), String(data.tjzt ?? ''), String(data.fqpjzt) === '1']);
        }
        return [Number(grid.p.page || 1), Number(grid.p.lastpage || 1), rows];
    }""")
    if state is None:
        return None
    current, last, data = state
    return current, last, [EvaluationRow(*row) for row in data]


def is_grid_query(response):
    return (
        evaluation_response(response, urlsplit(EVALUATION_URL).path)
        and parse_qs(urlsplit(response.url).query).get("doType") == ["query"]
    )


def load_list(page):
    with page.expect_response(is_grid_query, timeout=15000) as query:
        response = page.goto(EVALUATION_URL, wait_until="domcontentloaded")
        if not response or not response.ok or urlsplit(page.url).path != urlsplit(EVALUATION_URL).path:
            raise EvaluationError("未能进入学生评价页面，请检查登录和校园网连接。")
    if not query.value.ok:
        raise EvaluationError(f"教务系统读取评教列表失败（HTTP {query.value.status}）。")
    query.value.finished()
    for _ in range(60):
        state = grid_state(page)
        if state and page.evaluate("""() => {
            const grid = document.querySelector('#tempGrid');
            return Number(grid.p.records) === 0 || grid.querySelector('tr.jqgrow') !== null;
        }"""):
            return
        page.wait_for_timeout(250)
    raise EvaluationError("评教列表没有加载完成。")


def open_questionnaire(page, row):
    page.locator("#loading_status").wait_for(state="hidden", timeout=15000)
    target = page.locator(f"{ROWS}[id={json.dumps(row.dom_id)}]")
    previous_form = page.locator("#panel_content .xspj-body").element_handle(timeout=1000) if (
        page.locator("#panel_content .xspj-body").count()
    ) else None

    def is_questionnaire(response):
        if not evaluation_response(response, FORM_LOAD):
            return False
        data = parse_qs(response.request.post_data or "", keep_blank_values=True)
        return data.get("jxb_id") == [row.section] and data.get("jgh_id") == [row.teacher_token]

    with page.expect_response(is_questionnaire, timeout=15000) as loaded:
        target.locator("td[aria-describedby='tempGrid_tjztmc']").click(timeout=10000)
    if not loaded.value.ok:
        raise EvaluationError(f"教务系统打开问卷失败（HTTP {loaded.value.status}）。")
    if previous_form is not None:
        page.wait_for_function("(old) => !old.isConnected", arg=previous_form, timeout=10000)
    page.locator("#loading_status").wait_for(state="hidden", timeout=15000)
    page.locator(f"{SUBMIT}:enabled").wait_for(timeout=15000)


def rejection_reason(text):
    reasons = (
        (r"(?:满分|100\s*分).{0,20}(?:比例|限额|上限|名额|配额|限制|超过|超出)"
         r"|(?:比例|限额|上限|名额|配额|限制|超过|超出).{0,20}(?:满分|100\s*分)",
         "教务系统限制满分名额或比例"),
        (r"分数.{0,12}相同|评分.{0,12}相同|不可全部选择", "教务系统提示评分相同"),
        (r"(?:不能|不可|不允许).{0,12}(?:满分|最好)|满分.{0,10}(?:限制|超)", "教务系统限制全最高档"),
        (r"必填|请填写|请选择|字数", "教务系统要求补全表单"),
        (r"请勿使用|无法提交|不能提交|提交失败|数据异常|不允许|敏感词", "教务系统拒绝提交"),
    )
    return next((reason for pattern, reason in reasons if re.search(pattern, text)), None)


def site_message_for_display(message, private_values):
    message = unescape(message)
    for value in private_values:
        if value:
            message = message.replace(value, "[已隐藏]")
    message = re.sub(r"<[^>]*>", " ", message)
    message = re.sub(r"https?://\S+|[A-Za-z0-9_-]{24,}", "[已隐藏]", message)
    return " ".join(message.split())[:240]


def submit_questionnaire(page, row):
    try:
        page.wait_for_function("""selector => {
            const button = document.querySelector(selector);
            return button && !button.disabled && (
                typeof button.onclick === 'function' ||
                window.jQuery?._data?.(button, 'events')?.click?.length
            );
        }""", arg=SUBMIT, timeout=10000)
    except BrowserTimeout:
        raise EvaluationError("提交按钮没有初始化完成，尚未点击提交。") from None

    request_sent_at = None
    last_check = None
    check_error = None
    active_checks = set()
    submission_finished = False
    failed = False
    replies = []

    def track_request(request):
        nonlocal request_sent_at, last_check
        url = urlsplit(request.url)
        if url.hostname != "i.sjtu.edu.cn":
            return
        if url.path == SUBMIT_PATH and request.method == "POST":
            request_sent_at = monotonic()
        if url.path in SUBMISSION_VALIDATIONS:
            last_check = SUBMISSION_VALIDATIONS[url.path]
            active_checks.add(request)

    def track_response(response):
        nonlocal check_error
        if evaluation_response(response, SUBMIT_PATH):
            replies.append(response)
        url = urlsplit(response.url)
        check = SUBMISSION_VALIDATIONS.get(url.path)
        if url.hostname == "i.sjtu.edu.cn" and check and not response.ok:
            check_error = f"{check}返回 HTTP {response.status}"

    def finish_request(request):
        nonlocal check_error, failed, submission_finished
        url = urlsplit(request.url)
        if request in active_checks:
            active_checks.discard(request)
            if request.failure:
                check_error = f"{SUBMISSION_VALIDATIONS[url.path]}连接中断"
        if url.hostname == "i.sjtu.edu.cn" and url.path == SUBMIT_PATH and request.method == "POST":
            failed = bool(request.failure)
            submission_finished = not failed

    listeners = {
        "request": track_request,
        "response": track_response,
        "requestfinished": finish_request,
        "requestfailed": finish_request,
    }
    for event, callback in listeners.items():
        page.on(event, callback)

    try:
        click_timed_out = False
        try:
            page.locator(SUBMIT).click(timeout=10000)
        except BrowserTimeout:
            # 即使浏览器的点击调用超时，也可能已经发出了提交请求。
            click_timed_out = True
        preflight_deadline = monotonic() + 25
        response_error = None
        announced = False
        while True:
            page.wait_for_timeout(250)
            if replies and submission_finished:
                response = replies[-1]
                if not response.ok:
                    response_error = f"提交请求返回 HTTP {response.status}。"
                    break
                try:
                    result = response.json()
                except ValueError:
                    response_error = "服务器返回了无法解析的提交结果。"
                    break
                if not isinstance(result, str):
                    response_error = "服务器返回了未知格式的提交结果。"
                    break
                accepted = ("成功" in result or "successful" in result.lower()) and "失败" not in result
                if not accepted:
                    reason = rejection_reason(result) or "教务系统拒绝了该问卷"
                    dismiss_modal(page)
                    raise SubmissionRejected(reason, result)
                verify_submission(page, row)
                return

            if request_sent_at is not None:
                if not announced:
                    print("正式提交请求已发出，等待教务系统响应。", flush=True)
                    announced = True
                if failed or monotonic() >= request_sent_at + 60:
                    response_error = "提交请求连接中断。" if failed else "提交请求已发出，等待服务器回复超时。"
                    break
                continue
            if monotonic() >= preflight_deadline:
                if active_checks:
                    raise EvaluationError(f"{last_check}仍未完成，页面尚未发出正式提交请求。")
                if check_error:
                    raise EvaluationError(f"{check_error}，页面未发出正式提交请求。")
                if click_timed_out:
                    raise EvaluationError("提交按钮点击超时，未观察到正式提交请求。")
                prefix = f"完成{last_check}后" if last_check else "点击按钮后"
                raise EvaluationError(f"{prefix}，页面未发出正式提交请求。")
            if active_checks:
                continue

            dialogs = page.locator(".modal:visible .bootbox-body, [role=alertdialog]:visible")
            if not dialogs.count():
                dialogs = page.locator(".modal:visible, [role=dialog]:visible")
            dialog_text = "\n".join(dialog.inner_text() for dialog in dialogs.all())
            reason = rejection_reason(dialog_text)
            if reason:
                dismiss_modal(page)
                raise SubmissionRejected(reason, dialog_text)
            if re.search(r"提交|确认|确定", dialog_text):
                dismiss_modal(page)
    finally:
        for event, callback in listeners.items():
            page.remove_listener(event, callback)

    print("正在重新查询本项状态。", flush=True)
    check_page = page.context.new_page()
    try:
        verify_submission(check_page, row)
    except (EvaluationError, BrowserError):
        raise EvaluationError(f"{response_error}重新查询后仍无法确认本项已提交。") from None
    finally:
        check_page.close()
    load_list(page)


def dismiss_modal(page):
    button = page.locator(MODAL_OK)
    if button.count() > 1:
        raise EvaluationError("出现多个确认按钮，请在网页核对提交状态。")
    if button.count() == 1 and button.is_enabled():
        button.click(timeout=5000)
        return True
    return False


def verify_submission(page, row):
    # 教师加密编号每次查询都会变。收到成功响应后重新查询，用稳定字段核对。
    for _ in range(2):
        load_list(page)
        while True:
            current, last, rows = grid_state(page)
            matches = [item for item in rows if item.key == row.key]
            if len(matches) > 1:
                raise EvaluationError("服务器已返回提交成功，但列表有重名条目，请先在网页核对。")
            if matches and matches[0].status == "1":
                return
            if matches or current >= last:
                break
            advance_page(page, current)
    raise EvaluationError("服务器已返回提交成功，但重新查询后仍无法确认本项的提交状态。")


def advance_page(page, current):
    first = page.locator(ROWS).first
    previous = first.element_handle(timeout=1000) if first.count() else None
    with page.expect_response(is_grid_query, timeout=15000) as query:
        page.locator(NEXT).click(timeout=10000)
    if not query.value.ok:
        raise EvaluationError(f"教务系统翻页失败（HTTP {query.value.status}）。")
    if previous is not None:
        page.wait_for_function("(old) => !old.isConnected", arg=previous, timeout=10000)
    for _ in range(60):
        state = grid_state(page)
        if state and state[0] > current:
            return
        page.wait_for_timeout(250)
    raise EvaluationError("评教列表未能翻到下一页。")


def run(page, submit, *, private_values=()):
    completed = 0
    inspected = set()
    rejected = 0
    skipped = 0
    seen_withdrawn = set()
    while True:
        state = grid_state(page)
        if state is None:
            raise EvaluationError("评教列表未加载。")
        current, last, rows = state
        seen_withdrawn.update(row.key for row in rows if row.withdrawn)
        if any(row.status not in {"-1", "0", "1"} for row in rows if not row.withdrawn):
            raise EvaluationError("评教列表出现未知状态，请先在网页核对。")
        if len({row.key for row in rows}) != len(rows):
            raise EvaluationError("列表中有课程、教学班和教师同名的条目，请先在网页核对。")

        pending = [
            row for row in rows
            if row.status in {"-1", "0"} and not row.withdrawn and row.key not in inspected
        ]
        if not pending:
            if current >= last:
                break
            advance_page(page, current)
            continue

        row = pending[0]
        number = completed + rejected + skipped + 1
        try:
            open_questionnaire(page, row)
            answered = fill_evaluation(page)
        except (EvaluationError, BrowserTimeout) as exc:
            reason = str(exc) if isinstance(exc, EvaluationError) else "等待问卷加载或填写超时"
            print(f"第 {number} 项未处理：{reason}", file=sys.stderr, flush=True)
            skipped += 1
        else:
            if submit:
                try:
                    print(f"正在提交第 {number} 项。", flush=True)
                    submit_questionnaire(page, row)
                except SubmissionRejected as exc:
                    print(f"第 {number} 项未提交：{exc}。", file=sys.stderr, flush=True)
                    message = site_message_for_display(exc.site_message, private_values)
                    if message:
                        print(f"教务提示「{message}」", file=sys.stderr, flush=True)
                    rejected += 1
                except (EvaluationError, BrowserError):
                    print(f"第 {number} 项提交结果待核对，已确认 {completed} 项。", file=sys.stderr, flush=True)
                    raise
                else:
                    completed += 1
                    print(f"第 {number} 项已提交，填写 {answered} 道评分题。", flush=True)
            else:
                completed += 1
                print(f"第 {number} 项预检通过，填写 {answered} 道评分题。", flush=True)
        inspected.add(row.key)

    summary = f"{'已确认提交' if submit else '预检通过'} {completed} 项"
    if seen_withdrawn:
        summary += f"，网页标为已放弃 {len(seen_withdrawn)} 项"
    if skipped or rejected:
        raise EvaluationError(f"{summary}，仍有 {skipped + rejected} 项未完成。")
    suffix = "，列表已无待提交问卷。" if submit else "，未提交。"
    print(summary + suffix, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="预检全部待评表单，不提交")
    parser.add_argument("--manual-captcha", action="store_true", help="改用手动输入验证码")
    parser.add_argument("--user-key", help=".env 中账号的变量名")
    parser.add_argument("--password-key", help=".env 中密码的变量名")
    args = parser.parse_args()
    if bool(args.user_key) != bool(args.password_key):
        parser.error("--user-key 和 --password-key 需一起使用")
    stage = "准备登录"
    try:
        username, password = credentials(args.user_key, args.password_key)
        stage = "启动 Chrome"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=False)
            try:
                context = browser.new_context()
                stage = "登录并同步浏览器会话"
                authenticate(context, username, password, args.manual_captcha)
                stage = "打开学生评价页面"
                page = context.new_page()
                page.on("dialog", lambda dialog: (
                    dialog.accept() if dialog.type == "confirm"
                    and re.search(r"提交|评教|评价", dialog.message) else dialog.dismiss()
                ))
                load_list(page)
                stage = "处理待评问卷"
                run(page, submit=not args.dry_run, private_values=(username, password))
            finally:
                browser.close()
    except (EvaluationError, LoginError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (BrowserError, RequestException) as exc:
        message = str(exc)
        error = re.search(
            r"\b(?:net::ERR_[A-Z_]+|NS_ERROR_[A-Z_]+|strict mode violation|"
            r"Execution context was destroyed|Frame was detached|"
            r"Download is starting|navigation was interrupted|Target closed)\b", message,
        )
        operation = re.match(r"(?:Page|Browser|BrowserType|BrowserContext|Frame|Locator)\.\w+", message)
        detail = error[0] if error else type(exc).__name__
        if operation:
            detail = f"{operation[0]}, {detail}"
        print(f"{stage}失败（{detail}）。", file=sys.stderr)
        return 1
    except (RuntimeError, ValueError, EOFError):
        print("登录或验证失败。请检查账号、密码、校园网连接和验证码。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
