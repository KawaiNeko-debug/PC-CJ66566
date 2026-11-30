"""Progress logs for public runners; credentials and raw browser diagnostics stay private."""

import re
from urllib.parse import quote, quote_plus


PROGRESS_PREFIXES = (
    "打开", "等待", "已点击", "登录组件", "登录表单", "已提交", "Passport 登录成功",
    "PC SSO 会话建立成功", "活动页 SSO 校验成功", "检测到滑块", "滑块", "最后一次拖动",
    "移动端", "周年活动配置", "当前抽奖次数", "金豆兑换状态", "当前金豆不足", "第 ",
    "最终校验", "活动接口拒绝", "刷新活动页", "3D 模式", "登录挑战", "登录尚未完成",
)


def failure_reason(message):
    text = str(message).lower()
    if "登录挑战反复重置" in text or "登录挑战重复出现" in text:
        return "登录挑战重复出现，最终等待后仍未建立会话，需新 Runner"
    if "登录挑战" in text or "会话未建立" in text:
        return "登录挑战后等待会话超时，需新 Runner"
    for markers, reason in (
        (("最终抽奖次数校验失败",), "最终抽奖次数校验失败"),
        (("获取兑换状态失败", "获取金豆兑换状态失败"), "获取金豆兑换状态失败"),
        (("获取抽奖次数失败",), "获取抽奖次数失败"),
        (("活动接口未返回 json", "活动接口未返回有效 json"), "活动接口未返回有效 JSON"),
    ):
        if any(marker in text for marker in markers):
            return reason
    if "活动接口 http 失败" in text or "活动接口 http 请求失败" in text:
        status = re.search(r"\bhttp (\d{3}|0)\b", text)
        return "活动接口 HTTP 请求失败" + (f"（HTTP {status.group(1)}）" if status else "")
    if re.search(r"(?:账号|用户名).{0,8}(?:或密码)?(?:不正确|错误|不存在)|密码(?:不正确|错误)", text):
        return "登录页明确拒绝了账号或密码"
    for words, reason in (
        (("滑块", "captcha"), "滑块验证未通过"),
        (("活动码",), "活动码与批次不一致"),
        (("超时", "timeout", "timed out"), "页面或接口等待超时"),
        (("金豆不足",), "金豆不足，无法继续兑换"),
        (("网络", "connection", "net::"), "网络连接失败"),
        (("token", "鉴权", "会话", "登录"), "登录或会话验证未完成"),
    ):
        if any(word in text for word in words):
            return reason
    return "执行未完成，请查看上方阶段日志"


def safe_message(message, customer="", password=""):
    text = str(message).splitlines()[0] if str(message).splitlines() else ""
    # Raw exceptions can contain browser call logs, HTTP bodies, or session headers.
    if "执行失败:" in text or "账号执行失败：" in text:
        return "账号执行失败：" + failure_reason(text)
    if not text.startswith(PROGRESS_PREFIXES):
        return ""
    if any(word in text for word in ("异常:", "失败:", "读取滑块位置失败")):
        return text.split(":", 1)[0] + "（原始诊断已隐藏）"
    for secret in sorted({customer, password, customer.lower(), customer.upper()}, key=len, reverse=True):
        if secret:
            for value in {secret, quote(secret, safe=""), quote_plus(secret)}:
                text = text.replace(value, "[已隐藏]")
    text = re.sub(r"https?://\S+", "[页面地址]", text)
    text = re.sub(r"(?i)(?:bearer\s+|(?:token|cookie|secretkey|authorization|password)\s*[=:]\s*)\S+", "[会话已隐藏]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_.-]+", "[会话已隐藏]", text)
    return text.replace("::", "：").replace("\x1b", "")[:400]


def runner_log(context, message):
    from .storage import now
    print(f"[{now()[11:19]}] 账号槽位 {context['slot']} | 第 {context['attempt']}/4 轮 | {message}", flush=True)
