"""
PART ORD1 - the product message "Message Business" leaves in the thread.

POST /api/v1/conversations/start/ with `product_id` used to record only a
ConversationProductInterest row: the thread opened empty and the merchant
had no message to record the sale from (orders.create_order_from_chat only
accepts a source message that shares a Product). The same call now posts the
product into the conversation, once per (conversation, product), and not at
all once that product has an order.
"""

from unittest import mock

import pytest
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from chat.models import Conversation, Message
from orders.tests import factories
from products.models import Product

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_real_broadcast_or_push():
    """The intro message must not touch Redis / Celery from the test run."""
    with mock.patch("chat.views.notify_offline_recipient"), mock.patch(
        "chat.views.get_channel_layer"
    ), mock.patch("chat.views.async_to_sync"):
        yield


def _start(user, **body):
    return factories.client_for(user).post(
        reverse("chat:conversation-start"), body, format="json"
    )


def _product_messages(conversation, product):
    return Message.objects.filter(
        conversation=conversation,
        shared_content_type=ContentType.objects.get_for_model(Product),
        shared_object_id=product.pk,
    )


def test_start_with_product_posts_the_product_message(merchant, customer, product):
    response = _start(customer, business_id=merchant.id, product_id=product.id)

    assert response.status_code == 201
    conversation = Conversation.objects.get(pk=response.json()["id"])
    message = _product_messages(conversation, product).get()
    assert message.sender_id == customer.id
    assert message.text == ""
    assert message.conversation_id == conversation.id


def test_repeat_start_does_not_post_a_second_product_message(
    merchant, customer, product
):
    _start(customer, business_id=merchant.id, product_id=product.id)
    response = _start(customer, business_id=merchant.id, product_id=product.id)

    assert response.status_code == 200
    conversation = Conversation.objects.get(pk=response.json()["id"])
    assert _product_messages(conversation, product).count() == 1


def test_second_product_gets_its_own_message(merchant, customer, product):
    second = factories.make_product(merchant, price="40.00", currency="EGP")

    _start(customer, business_id=merchant.id, product_id=product.id)
    _start(customer, business_id=merchant.id, product_id=second.id)

    conversation = Conversation.objects.get()
    assert _product_messages(conversation, product).count() == 1
    assert _product_messages(conversation, second).count() == 1


def test_no_product_message_once_the_product_has_an_order(
    merchant, customer, product, conversation
):
    # The order is recorded against a message of its own (a plain text one),
    # so this exercises the order check rather than the "already shared" one.
    source = factories.make_message(conversation, customer, text="I want this one")
    factories.make_order(
        merchant, customer, product, conversation=conversation, message=source
    )

    response = _start(customer, business_id=merchant.id, product_id=product.id)

    assert response.status_code == 200
    assert _product_messages(conversation, product).count() == 0
    assert Message.objects.filter(conversation=conversation).count() == 1


def test_start_without_product_posts_nothing(merchant, customer):
    response = _start(customer, business_id=merchant.id)

    assert response.status_code == 201
    assert Message.objects.count() == 0


def test_start_with_recipient_id_posts_nothing(merchant, customer):
    response = _start(customer, recipient_id=merchant.user_id)

    assert response.status_code == 201
    assert Message.objects.count() == 0


def test_rejected_product_posts_nothing(merchant, other_product, customer):
    response = _start(customer, business_id=merchant.id, product_id=other_product.id)

    assert response.status_code == 404
    assert Message.objects.count() == 0


def test_intro_message_is_broadcast_and_pushed(merchant, customer, product):
    with mock.patch("chat.views.notify_offline_recipient") as push, mock.patch(
        "chat.views.get_channel_layer"
    ) as layer, mock.patch("chat.views.async_to_sync") as to_sync, mock.patch(
        "chat.views.cache.get", return_value=None
    ):
        response = _start(customer, business_id=merchant.id, product_id=product.id)

    assert response.status_code == 201
    conversation_id = response.json()["id"]
    # async_to_sync(group_send) returns the wrapper that is then called with
    # the payload, so the mock's own return value carries the call.
    to_sync.assert_called_once_with(layer.return_value.group_send)
    send = to_sync.return_value
    send.assert_called_once()
    group, payload = send.call_args.args
    assert group == f"conversation_{conversation_id}"
    assert payload["type"] == "chat.message"
    assert payload["message"]["shared_content"]["content_type"] == "product"
    # The customer is not the one who needs the notification.
    message = Message.objects.get()
    push.delay.assert_called_once_with(message.id)
