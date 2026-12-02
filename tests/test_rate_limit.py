from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineQuery, Update
from telegram.error import BadRequest

from bot import rate_limit
from bot.ai import ask_ooxx_move, translate
from bot.callbacks import error_handler
from bot.rate_limit import (
    MAX_CALLS,
    RateLimitExceeded,
    SlidingWindowLimiter,
    acquire_external_call,
    notify_rate_limited,
    track_request,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture(autouse=True)
def fresh_limiter(mocker, clock):
    """每個測試用全新的 limiter，並在結束後把「目前請求」清掉，不影響其他測試。"""
    limiter = SlidingWindowLimiter(MAX_CALLS, 60, clock=clock)
    mocker.patch("bot.rate_limit.limiter", limiter)
    token = rate_limit._current_request.set(None)
    yield limiter
    rate_limit._current_request.reset(token)


async def start_request(make_update, user_id=111):
    """模擬 app.py 在每個 Update 最一開始跑的 track_request。"""
    update = make_update()
    update.effective_user.id = user_id
    await track_request(update, MagicMock())
    return update


# ---- SlidingWindowLimiter ---------------------------------------------------


def test_limiter_allows_up_to_max_calls_then_blocks(clock):
    limiter = SlidingWindowLimiter(5, 60, clock=clock)

    assert [limiter.try_acquire(1) for _ in range(5)] == [0.0] * 5
    assert limiter.try_acquire(1) == pytest.approx(60)


def test_limiter_counts_each_user_separately(clock):
    limiter = SlidingWindowLimiter(5, 60, clock=clock)
    for _ in range(5):
        limiter.try_acquire(1)

    assert limiter.try_acquire(2) == 0.0


def test_limiter_frees_slots_as_the_window_slides(clock):
    limiter = SlidingWindowLimiter(5, 60, clock=clock)
    limiter.try_acquire(1)
    clock.now += 30
    for _ in range(4):
        limiter.try_acquire(1)

    clock.now += 29
    assert limiter.try_acquire(1) == pytest.approx(1)  # 最早那次還差 1 秒才滿 60 秒
    clock.now += 1
    assert limiter.try_acquire(1) == 0.0


def test_limiter_does_not_count_blocked_attempts(clock):
    limiter = SlidingWindowLimiter(5, 60, clock=clock)
    for _ in range(5):
        limiter.try_acquire(1)
    for _ in range(10):
        limiter.try_acquire(1)  # 被擋下的不該延長等待時間

    clock.now += 60
    assert limiter.try_acquire(1) == 0.0


def test_limiter_notifies_once_per_period(clock):
    limiter = SlidingWindowLimiter(5, 60, clock=clock)

    assert limiter.should_notify(1) is True
    assert limiter.should_notify(1) is False
    clock.now += 60
    assert limiter.should_notify(1) is True


def test_limiter_prunes_idle_users(mocker, clock):
    mocker.patch("bot.rate_limit._PRUNE_THRESHOLD", 2)
    limiter = SlidingWindowLimiter(5, 60, clock=clock)
    for user_id in (1, 2, 3):
        limiter.try_acquire(user_id)

    clock.now += 60
    limiter.try_acquire(4)

    assert set(limiter._calls) == {4}


# ---- acquire_external_call --------------------------------------------------


def test_acquire_without_a_user_request_is_unlimited():
    for _ in range(MAX_CALLS * 3):
        acquire_external_call()


async def test_acquire_charges_once_per_update(make_update, fresh_limiter):
    await start_request(make_update)

    for _ in range(MAX_CALLS * 3):  # 例如 TDX 換 token＋查兩支 API，都算同一次
        acquire_external_call()

    assert len(fresh_limiter._calls[111]) == 1


async def test_acquire_raises_after_max_updates_per_minute(make_update):
    for _ in range(MAX_CALLS):
        await start_request(make_update)
        acquire_external_call()

    await start_request(make_update)
    with pytest.raises(RateLimitExceeded) as exc_info:
        acquire_external_call()
    assert exc_info.value.retry_after == pytest.approx(60)


async def test_acquire_is_per_user(make_update):
    for _ in range(MAX_CALLS):
        await start_request(make_update, user_id=1)
        acquire_external_call()

    await start_request(make_update, user_id=2)
    acquire_external_call()


async def test_updates_that_never_hit_an_api_are_free(make_update):
    for _ in range(MAX_CALLS * 3):  # 例如捷運選單命中快取、玩遊戲
        await start_request(make_update)

    await start_request(make_update)
    acquire_external_call()


async def test_track_request_without_user_clears_the_request(make_update):
    await start_request(make_update)
    update = make_update()
    update.effective_user = None

    await track_request(update, MagicMock())

    assert rate_limit._current_request.get() is None


# ---- 各模組接上限流 ---------------------------------------------------------


async def exhaust(make_update, user_id=111):
    for _ in range(MAX_CALLS):
        await start_request(make_update, user_id)
        acquire_external_call()
    await start_request(make_update, user_id)


async def test_translate_raises_without_calling_gemini(mocker, make_update):
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock()
    mocker.patch("bot.ai._client", client)
    await exhaust(make_update)

    with pytest.raises(RateLimitExceeded):
        await translate("你好", "日文")
    client.aio.models.generate_content.assert_not_awaited()


async def test_ooxx_falls_back_to_local_move_when_limited(mocker, make_update):
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock()
    mocker.patch("bot.ai._client", client)
    await exhaust(make_update)

    assert await ask_ooxx_move([" "] * 9) is None
    client.aio.models.generate_content.assert_not_awaited()


async def test_weather_raises_before_calling_cwa(mocker, make_update):
    mocker.patch("bot.weather.CWA_API_KEY", "key")
    client_cls = mocker.patch("bot.weather.httpx.AsyncClient")
    await exhaust(make_update)

    from bot.weather import fetch_daily_weather_text

    with pytest.raises(RateLimitExceeded):
        await fetch_daily_weather_text("臺北市")
    client_cls.assert_not_called()


@pytest.mark.parametrize("module", ["bot.thsr", "bot.mrt"])
async def test_tdx_raises_before_any_http_call(mocker, make_update, module):
    mocker.patch(f"{module}.TDX_CLIENT_ID", "id")
    mocker.patch(f"{module}.TDX_CLIENT_SECRET", "secret")
    mocker.patch.dict(f"{module}._token_cache", {"access_token": None, "expires_at": 0})
    client_cls = mocker.patch(f"{module}.httpx.AsyncClient")
    await exhaust(make_update)

    import importlib

    tdx_get = importlib.import_module(module)._tdx_get
    with pytest.raises(RateLimitExceeded):
        await tdx_get("/some/path")
    client_cls.assert_not_called()


# ---- 通知使用者 -------------------------------------------------------------


async def test_notify_replies_to_message(make_update):
    update = make_update("/trans_jp 你好")
    update.inline_query = None
    update.effective_message = update.message

    await notify_rate_limited(update, RateLimitExceeded(12.3))

    update.message.reply_text.assert_awaited_once()
    text = update.message.reply_text.call_args.args[0]
    assert f"每分鐘最多 {MAX_CALLS} 次" in text
    assert "13 秒" in text


async def test_notify_only_once_per_period(make_update):
    update = make_update("hi")
    update.inline_query = None
    update.effective_message = update.message

    await notify_rate_limited(update, RateLimitExceeded(10))
    await notify_rate_limited(update, RateLimitExceeded(9))

    update.message.reply_text.assert_awaited_once()


async def test_notify_uses_alert_for_callback(make_callback_update):
    update = make_callback_update("thsrfare:dest:1")
    update.inline_query = None

    await notify_rate_limited(update, RateLimitExceeded(10))

    update.callback_query.answer.assert_awaited_once()
    assert update.callback_query.answer.call_args.kwargs["show_alert"] is True


async def test_notify_falls_back_to_message_when_callback_already_answered(make_callback_update):
    update = make_callback_update("weather:period:week:臺北市")
    update.inline_query = None
    update.callback_query.answer = AsyncMock(side_effect=BadRequest("Query is too old"))
    update.effective_message = update.callback_query.message
    update.effective_message.reply_text = AsyncMock()

    await notify_rate_limited(update, RateLimitExceeded(10))

    update.effective_message.reply_text.assert_awaited_once()


async def test_notify_inline_query_shows_button_and_sends_nothing(make_update):
    update = make_update()
    inline_query = MagicMock(spec=InlineQuery)
    inline_query.answer = AsyncMock()
    update.inline_query = inline_query

    await notify_rate_limited(update, RateLimitExceeded(10))

    args, kwargs = inline_query.answer.call_args
    assert args[0] == []
    assert "太頻繁" in kwargs["button"].text
    update.message.reply_text.assert_not_awaited()


async def test_error_handler_notifies_instead_of_logging_error(mocker):
    notify = mocker.patch("bot.callbacks.notify_rate_limited", new=AsyncMock())
    logger_mock = mocker.patch("bot.callbacks.logger")
    update = MagicMock(spec=Update)
    context = MagicMock()
    context.error = RateLimitExceeded(5)

    await error_handler(update, context)

    notify.assert_awaited_once_with(update, context.error)
    logger_mock.error.assert_not_called()
