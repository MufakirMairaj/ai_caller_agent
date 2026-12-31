import pytest

from app.state import CallContext, CallState, InvalidTransition, is_affirmative


@pytest.mark.parametrize("t", ["yes", "Yes please confirm it", "yeah go ahead", "ok sure", "that's right", "haan ji"])
def test_affirmative(t):
    assert is_affirmative(t)


@pytest.mark.parametrize("t", ["no", "yes but add one more milk", "wait", "actually change it", "not yet", "", "what?"])
def test_not_affirmative(t):
    assert not is_affirmative(t)


def test_flow_and_invalid_transition():
    c = CallContext()
    with pytest.raises(InvalidTransition):
        c.go(CallState.SAVED)
    c.on_user_utterance("I'm good")
    assert c.state == CallState.SMALL_TALK
    c.on_user_utterance("do you have rice")
    assert c.state == CallState.DISCOVERY


def test_confirmation_requires_yes_after_summary():
    c = CallContext()
    c.cart.set("P001", "Rice", 100, 1)
    c.on_cart_changed()
    c.customer_name, c.phone = "Ali", "03001234567"
    c.on_details_set()
    assert c.can_place_order()[0] is False
    c.on_summary_read()
    assert c.state == CallState.CONFIRMATION
    assert c.can_place_order()[0] is False  # no yes yet
    c.on_user_utterance("no wait")
    assert c.can_place_order()[0] is False
    c.on_summary_read()
    c.on_user_utterance("yes please")
    assert c.can_place_order()[0] is True
    # changing the cart afterwards invalidates
    c.cart.set("P002", "Sugar", 50, 1)
    c.on_cart_changed()
    assert c.can_place_order()[0] is False
    assert c.state == CallState.ORDER_BUILDING
