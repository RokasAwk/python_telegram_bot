"""每個使用者呼叫外部 API（Gemini、中央氣象署、TDX）的頻率限制：每分鐘最多 MAX_CALLS 次。

計次單位是「一則使用者的請求（一個 Update）真的打到外部 API」：
- 同一個請求裡打好幾支 API（例如 TDX 先換 token 再查資料、捷運一次抓出入口＋設施）只算一次
- 命中快取、沒有真的發出外部請求的操作（例如捷運選單已快取的那幾層）不算
- 被擋下的請求不計入次數

運作方式：
1. app.py 用 group=-2 的 TypeHandler 在每個 Update 最一開始呼叫 track_request，記下「現在是誰的請求」
2. 各模組在真的發出外部請求前呼叫 acquire_external_call()；超過上限就丟 RateLimitExceeded
3. 例外一路往上丟到 callbacks.error_handler，由 notify_rate_limited 告訴使用者稍後再試
"""

import contextvars
import math
import time
from collections import deque
from dataclasses import dataclass

from telegram import InlineQueryResultsButton, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .config import logger

MAX_CALLS = 5
PERIOD_SECONDS = 60

# 使用者數超過這個量時，順手清掉一個週期內都沒用過的人，避免 dict 無限長大
_PRUNE_THRESHOLD = 1000


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"rate limited, retry after {retry_after:.1f}s")
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """滑動視窗：記下每個 key 最近 period 秒內成功的呼叫時間，滿 max_calls 次就擋。"""

    def __init__(self, max_calls: int, period: float, clock=time.monotonic):
        self.max_calls = max_calls
        self.period = period
        self._clock = clock
        self._calls: dict[int, deque[float]] = {}
        # 每個 key 上次被提醒「太頻繁」的時間，同一個週期內只提醒一次，避免被擋的訊息本身變成洗版
        self._notified_at: dict[int, float] = {}

    def try_acquire(self, key: int) -> float:
        """成功就記一次並回傳 0；超過上限回傳還要等幾秒（不記次）。"""
        now = self._clock()
        if len(self._calls) > _PRUNE_THRESHOLD:
            self._prune(now)

        calls = self._calls.setdefault(key, deque())
        while calls and now - calls[0] >= self.period:
            calls.popleft()

        if len(calls) >= self.max_calls:
            return self.period - (now - calls[0])

        calls.append(now)
        return 0.0

    def should_notify(self, key: int) -> bool:
        now = self._clock()
        last = self._notified_at.get(key)
        if last is not None and now - last < self.period:
            return False
        self._notified_at[key] = now
        return True

    def _prune(self, now: float) -> None:
        stale = [k for k, calls in self._calls.items() if not calls or now - calls[-1] >= self.period]
        for k in stale:
            del self._calls[k]
            self._notified_at.pop(k, None)


limiter = SlidingWindowLimiter(MAX_CALLS, PERIOD_SECONDS)


@dataclass
class _RequestState:
    user_id: int
    charged: bool = False


# 目前這個 Update 是誰發的、是否已經扣過次數。
# block=False 的 handler 會在新 task 裡跑，task 建立時會複製 context，
# 存的是同一個 _RequestState 物件，所以扣次的狀態也會共用。
_current_request: contextvars.ContextVar[_RequestState | None] = contextvars.ContextVar(
    "current_request", default=None
)


async def track_request(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user if isinstance(update, Update) else None
    _current_request.set(_RequestState(user.id) if user else None)


def acquire_external_call() -> None:
    """在真的發出外部 API 請求前呼叫。超過頻率上限時丟 RateLimitExceeded。

    不是由使用者觸發的呼叫（沒有對應的 Update，例如背景工作）不受限制。
    """
    state = _current_request.get()
    if state is None or state.charged:
        return
    retry_after = limiter.try_acquire(state.user_id)
    if retry_after > 0:
        raise RateLimitExceeded(retry_after)
    state.charged = True


def rate_limited_text(retry_after: float) -> str:
    seconds = max(1, math.ceil(retry_after))
    return f"⏳ 查詢太頻繁了，每分鐘最多 {MAX_CALLS} 次，{seconds} 秒後再試～"


async def notify_rate_limited(update: Update, error: RateLimitExceeded) -> None:
    """依 Update 的種類，用最不打擾的方式告訴使用者被限流了。"""
    user = update.effective_user
    logger.info("使用者 %s 呼叫外部 API 超過頻率上限", user.id if user else None)
    text = rate_limited_text(error.retry_after)

    try:
        # inline query：輸入框上方顯示提示按鈕，不送出任何訊息
        if update.inline_query is not None:
            await update.inline_query.answer(
                [],
                cache_time=0,
                button=InlineQueryResultsButton(text=text, start_parameter="rate_limited"),
            )
            return

        if user is not None and not limiter.should_notify(user.id):
            return

        # 按鈕：優先用彈窗提示；handler 已經 answer 過的話會失敗，改成在聊天室回一則訊息
        if update.callback_query is not None:
            try:
                await update.callback_query.answer(text, show_alert=True)
                return
            except TelegramError:
                pass

        if update.effective_message is not None:
            await update.effective_message.reply_text(text)
        elif update.effective_chat is not None:
            await update.get_bot().send_message(update.effective_chat.id, text)
    except TelegramError:
        logger.exception("通知使用者被限流時失敗")
