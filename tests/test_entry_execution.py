import pytest

from entry_execution import execute_entry, recover_open_entries


class Response:
    def __init__(self, value):
        self.value = value

    def json(self):
        return self.value


@pytest.mark.parametrize(("side", "idx", "prefix"), [
    ("Buy", 1, "PB-L-"),
    ("Sell", 2, "PB-S-"),
])
def test_partial_fill_is_cancelled_before_return_without_market_fallback(side, idx, prefix):
    events = []
    states = iter(["PartiallyFilled", "PartiallyFilled", "Cancelled"])

    def post(path, body):
        events.append((path, body.copy()))
        if path.endswith("/create"):
            return Response({"retCode": 0, "result": {"orderId": "123"}})
        return Response({"retCode": 0})

    def get(path, params):
        events.append((path, params.copy()))
        if path.endswith("/position/list"):
            return Response({"retCode": 0, "result": {"list": [
                {"positionIdx": idx, "side": side, "size": "0.4", "avgPrice": "100"}
            ]}})
        status = next(states)
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": status, "cumExecQty": "0.4"}
        ]}})

    fill = execute_entry(
        symbol="BTCUSDT", side=side, position_idx=idx, prefix=prefix,
        qty="1", stop="95" if side == "Buy" else "105", limit_price="100",
        get=get, post=post, sleep=lambda _: None, log=lambda _: None,
        notify=lambda _: None,
    )

    assert fill == (0.4, 100.0)
    creates = [body for path, body in events if path.endswith("/create")]
    assert len(creates) == 1
    assert creates[0]["stopLoss"] in ("95", "105")
    assert creates[0]["orderLinkId"].startswith(prefix)
    assert len(creates[0]["orderLinkId"]) <= 36
    assert any(path.endswith("/cancel") for path, _ in events)


def test_market_fallback_waits_for_confirmed_cancellation():
    events = []
    states = iter([
        ("New", "0"), ("New", "0"), ("New", "0"),
        ("New", "0"), ("New", "0"), ("New", "0"),
        ("New", "0"), ("Cancelled", "0"), ("Filled", "1"),
    ])

    def post(path, body):
        events.append(("post", path, body.copy()))
        return Response({"retCode": 0, "result": {"orderId": "123"}})

    def get(path, params):
        if path.endswith("/position/list"):
            return Response({"retCode": 0, "result": {"list": [
                {"positionIdx": 1, "side": "Buy", "size": "1", "avgPrice": "100"}
            ]}})
        state, qty = next(states)
        events.append(("status", state, qty))
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": state, "cumExecQty": qty}
        ]}})

    assert execute_entry(
        symbol="BTCUSDT", side="Buy", position_idx=1, prefix="PB-L-",
        qty="1", stop="95", limit_price="100", get=get, post=post,
        sleep=lambda _: None, log=lambda _: None, notify=lambda _: None,
    ) == (1, 100)
    cancel_confirmed = events.index(("status", "Cancelled", "0"))
    market_index = next(i for i, event in enumerate(events)
                        if event[0] == "post" and event[2].get("orderType") == "Market")
    assert market_index > cancel_confirmed


def test_partial_fill_triggers_cancel_without_another_status_poll():
    events = []
    statuses = iter(["New", "PartiallyFilled", "Cancelled"])

    def post(path, body):
        events.append("cancel" if path.endswith("/cancel") else "create")
        return Response({"retCode": 0})

    def get(path, params):
        if path.endswith("/position/list"):
            return Response({"retCode": 0, "result": {"list": [
                {"positionIdx": 1, "side": "Buy", "size": "0.5", "avgPrice": "100"}
            ]}})
        status = next(statuses)
        events.append(status)
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": status, "cumExecQty": "0.5" if status != "New" else "0"}
        ]}})

    assert execute_entry(
        symbol="BTCUSDT", side="Buy", position_idx=1, prefix="PB-L-",
        qty="1", stop="95", limit_price="100", get=get, post=post,
        sleep=lambda _: None, log=lambda _: None, notify=lambda _: None,
    ) == (0.5, 100)
    assert events.index("cancel") == events.index("PartiallyFilled") + 1


def test_ambiguous_create_and_failed_cancel_never_duplicate_order():
    posts = []
    statuses = iter(["PartiallyFilled", "PartiallyFilled", "Cancelled"])

    def post(path, body):
        posts.append((path, body.copy()))
        if path.endswith("/create"):
            raise TimeoutError("response lost")
        return Response({"retCode": 10016, "retMsg": "temporary error"})

    def get(path, params):
        if path.endswith("/position/list"):
            return Response({"retCode": 0, "result": {"list": [
                {"positionIdx": 1, "side": "Buy", "size": "0.5", "avgPrice": "100"}
            ]}})
        status = next(statuses)
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": status, "cumExecQty": "0.5"}
        ]}})

    assert execute_entry(
        symbol="BTCUSDT", side="Buy", position_idx=1, prefix="PB-L-",
        qty="1", stop="95", limit_price="100", get=get, post=post,
        sleep=lambda _: None, log=lambda _: None, notify=lambda _: None,
    ) == (0.5, 100)
    assert len([path for path, _ in posts if path.endswith("/create")]) == 1
    assert any(path.endswith("/cancel") for path, _ in posts)


def test_unconfirmed_cancel_never_triggers_fallback():
    posts = []
    sleeps = []

    def post(path, body):
        posts.append((path, body.copy()))
        return Response({"retCode": 0} if path.endswith("/create") else {"retCode": 10016})

    def get(_path, _params):
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": "New", "cumExecQty": "0"}
        ]}})

    def sleep(_seconds):
        sleeps.append(1)
        if len(sleeps) == 12:
            raise RuntimeError("stop test")

    with pytest.raises(RuntimeError, match="stop test"):
        execute_entry(
            symbol="BTCUSDT", side="Buy", position_idx=1, prefix="PB-L-",
            qty="1", stop="95", limit_price="100", get=get, post=post,
            sleep=sleep, log=lambda _: None, notify=lambda _: None,
        )
    assert len([body for path, body in posts if path.endswith("/create")]) == 1
    assert any(path.endswith("/cancel") for path, _ in posts)


def test_market_cancelled_without_fill_does_not_report_position():
    def post(_path, _body):
        return Response({"retCode": 0})

    def get(_path, _params):
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": "Cancelled", "cumExecQty": "0"}
        ]}})

    assert execute_entry(
        symbol="BTCUSDT", side="Buy", position_idx=1, prefix="PB-L-",
        qty="1", stop="95", limit_price="", get=get, post=post,
        sleep=lambda _: None, log=lambda _: None, notify=lambda _: None,
    ) is None


def test_minimum_order_rejection_does_not_wait_or_submit_fallback():
    posts = []

    def post(path, body):
        posts.append((path, body))
        return Response({"retCode": 110094, "retMsg": "Order does not meet minimum order value"})

    def unexpected(*_args):
        pytest.fail("a definitively rejected order must not be reconciled or retried")

    assert execute_entry(
        symbol="XMRUSDT", side="Sell", position_idx=2, prefix="PB-S-",
        qty="0.01", stop="400", limit_price="350",
        get=unexpected, post=post, sleep=unexpected, log=lambda _: None,
        notify=lambda _: None,
    ) is None
    assert len(posts) == 1


def test_recovery_cancels_only_own_entry_orders():
    posts = []
    open_orders = [
        {"symbol": "BTCUSDT", "side": "Buy", "positionIdx": 1,
         "orderLinkId": "PB-L-abc", "reduceOnly": False},
        {"symbol": "ETHUSDT", "side": "Buy", "positionIdx": 1,
         "orderLinkId": "manual", "reduceOnly": False},
        {"symbol": "SOLUSDT", "side": "Sell", "positionIdx": 2,
         "orderLinkId": "PB-S-abc", "reduceOnly": False},
    ]

    def get(path, params):
        if "orderLinkId" not in params:
            return Response({"retCode": 0, "result": {"list": open_orders}})
        return Response({"retCode": 0, "result": {"list": [
            {"orderStatus": "Cancelled", "cumExecQty": "0"}
        ]}})

    def post(path, body):
        posts.append((path, body))
        return Response({"retCode": 0})

    assert recover_open_entries(
        side="Buy", position_idx=1, prefix="PB-L-", get=get, post=post,
        sleep=lambda _: None, log=lambda _: None, notify=lambda _: None,
    )
    assert len(posts) == 1
    assert posts[0][1]["orderLinkId"] == "PB-L-abc"


def test_recovery_blocks_on_failed_order_query():
    assert not recover_open_entries(
        side="Buy", position_idx=1, prefix="PB-L-",
        get=lambda *_args: Response({"retCode": 10001, "retMsg": "bad request"}),
        post=lambda *_args: None, sleep=lambda _: None,
        log=lambda _: None, notify=lambda _: None,
    )


def test_recovery_waits_for_partially_filled_position():
    observations = []

    def get(path, params):
        if path.endswith("/position/list"):
            observations.append("position")
            return Response({"retCode": 0, "result": {"list": [
                {"side": "Buy", "positionIdx": 1, "size": "0.5", "avgPrice": "100"}
            ]}})
        if "orderLinkId" in params:
            return Response({"retCode": 0, "result": {"list": [
                {"orderStatus": "Cancelled", "cumExecQty": "0.5"}
            ]}})
        return Response({"retCode": 0, "result": {"list": [
            {"symbol": "BTCUSDT", "side": "Buy", "positionIdx": 1,
             "orderLinkId": "PB-L-abc", "reduceOnly": False}
        ]}})

    assert recover_open_entries(
        side="Buy", position_idx=1, prefix="PB-L-", get=get,
        post=lambda *_args: Response({"retCode": 0}), sleep=lambda _: None,
        log=lambda _: None, notify=lambda _: None,
    )
    assert observations == ["position"]
