"""
Part SD5 - chat creation paths shared by the HTTP views and the demo seed.

start_conversation() is the logic that used to live inline in
ConversationStartView.post (find or create the two-person conversation and
record the product interest). ConversationStartView now calls it.

send_message() persists a Message (optionally sharing one object, e.g. a
Product) and then runs the same product-interest recording that
MessageSendView runs after saving. It deliberately does NOT broadcast on
the channel layer and does NOT dispatch the offline push: those steps stay
in MessageSendView, and the demo seed must not queue push tasks for
thousands of fake messages.
"""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from chat.models import (
    Conversation,
    ConversationParticipant,
    ConversationProductInterest,
    Message,
)
from chat.product_interest import (
    record_product_interest,
    record_shared_product_interest,
)


def find_conversation(user, recipient):
    """The existing conversation between the two users, or None."""
    return (
        Conversation.objects.filter(participants__user=user)
        .filter(participants__user=recipient)
        .distinct()
        .first()
    )


def start_conversation(*, user, recipient, product=None):
    """
    Find or create the conversation between `user` and `recipient`.
    Returns (conversation, created). With `product`, the product interest
    is recorded (an existing row only gets last_opened_at moved).
    """
    existing = find_conversation(user, recipient)
    if existing is not None:
        if product is not None:
            record_product_interest(
                conversation=existing,
                customer=user,
                product=product,
                source=ConversationProductInterest.Source.CONVERSATION_START,
                touch=True,
            )
        return existing, False

    with transaction.atomic():
        conversation = Conversation.objects.create()
        ConversationParticipant.objects.create(conversation=conversation, user=user)
        ConversationParticipant.objects.create(
            conversation=conversation, user=recipient
        )
        if product is not None:
            record_product_interest(
                conversation=conversation,
                customer=user,
                product=product,
                source=ConversationProductInterest.Source.CONVERSATION_START,
                touch=True,
            )
    return conversation, True


def ensure_product_intro_message(*, conversation, customer, product):
    """
    Part ORD1 - the product message the product screen's "Message Business"
    button leaves in the thread.

    Without it the customer's interest lives only in a
    ConversationProductInterest row: the thread opens empty, the merchant
    cannot tell which product the customer means, and
    orders.services.create_order_from_chat has no source message to accept
    (it requires a message that shares a Product).

    Idempotent on purpose, so tapping the button again only re-opens the
    thread:
      * a product this conversation already shares is never posted twice;
      * nothing is posted when an order for that product already exists in
        this conversation.

    Returns the created Message, or None when nothing was posted (no
    product given, already shared, or already ordered).
    """
    if product is None:
        return None

    product_ct = ContentType.objects.get_for_model(product)
    already_shared = Message.objects.filter(
        conversation=conversation,
        shared_content_type=product_ct,
        shared_object_id=product.pk,
    ).exists()
    if already_shared:
        return None

    # Local import: orders.models imports chat.models, and this module is
    # imported by chat.views while the app registry is being set up.
    from orders.models import Order

    if Order.objects.filter(conversation=conversation, product=product).exists():
        return None

    return send_message(
        conversation=conversation, sender=customer, shared_content=product
    )


def send_message(*, conversation, sender, text="", shared_content=None):
    """
    Save a message from `sender` (must be a participant) and record the
    shared-product interest when `shared_content` is a Product of the other
    participant's business. Returns the Message.
    """
    is_participant = ConversationParticipant.objects.filter(
        conversation=conversation, user=sender
    ).exists()
    if not is_participant:
        raise ValueError("sender is not a participant of this conversation")

    fields = {}
    if shared_content is not None:
        fields["shared_content_type"] = ContentType.objects.get_for_model(
            shared_content
        )
        fields["shared_object_id"] = shared_content.pk
    message = Message.objects.create(
        conversation=conversation, sender=sender, text=text, **fields
    )
    record_shared_product_interest(message=message, sender=sender)
    return message
