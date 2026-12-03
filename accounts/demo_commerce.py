"""
SD5 - deterministic demo chats and orders for `seed_demo --commerce`.

FORMULAS (SD6 reads these)
Customers i = 1..N (demo_c001..), traders j = 1..M (demo_t001..). Every chat
and order goes through the real code paths: chat.services.start_conversation /
send_message and orders.services.create_order_from_chat / change_order_status.
No counter or business table is written directly (only timestamps, see below).

    customer chat  customer i <-> trader j   when (i + j) % 2 == 0
    trader chat    trader k <-> trader j     when k < j and (k + j) % 5 == 0
                   (one conversation per pair, started by the smaller index k)
    messages       customer chat: "start" by the customer, "reply" by the
                   trader, "product" by the customer (shares trader j's first
                   active product; this is the shared-product path of the API,
                   so it records the ConversationProductInterest).
                   trader chat: "start" by k, "reply" by j.
                   Text = "[demo-commerce] <tag> <start|reply|product>", with
                   tag c{i:03d}-t{j:03d} or t{k:03d}-t{j:03d}.
    order          for a customer chat when (i + j) % 4 != 0, created by trader j
                   from the "product" message:
                     quantity   = ((i + j) % 5) + 1
                     unit price = 100 + 10 * ((i * j) % 9)  (product currency, EGP)
                     total      = quantity * unit price
                     status     = STATUSES[((i + j) // 4) % 6]
    STATUSES = pending, confirmed, processing, shipped, delivered, cancelled
    (the spec's "completed" is the real status "delivered").
    Why (i + j) // 4 and not (i + j) % 6: chats exist only for even i + j and
    orders only for (i + j) % 4 == 2, so (i + j) % 6 could only be 0, 2 or 4
    (pending, processing, delivered). (i + j) // 4 walks through six consecutive
    values for six consecutive orders of a trader, so every trader gets all six
    statuses whenever customers >= 24 (any number of traders).
    Path to each status, one OrderEvent per step after the "created" event:
      pending -; confirmed 1 step; processing 2; shipped 3; delivered 4;
      cancelled 1 (pending -> cancelled).

TIMESTAMPS (a = i for customer chats, k for trader chats; j = trader index)
    base = today 00:00 UTC - ((a*5 + j*3) % 30) days + ((a + j) % 24) hours;
    if base + 15 minutes would be in the future the base moves back one day.
    +0 conversation (+ participants), +1 start, +2 reply, +3 product message,
    +10 order created_at, +11 "created" event, +11+n the n-th status event.
    Written with queryset.update() (OrderEvent.save is blocked; update()
    bypasses it) and only for rows created in this run.

EXPECTED AT THE TEST SIZE: 6 traders x 24 customers
    conversations 75 (customer 72 + trader 3: t001-t004, t002-t003, t004-t006),
    messages 222, orders 36, order events 102.
    trader  customer chats  trader chats  orders  statuses  total (EGP)
    t001    12              1             6       all six   2540.00
    t002    12              1             6       all six   2610.00
    t003    12              1             6       all six   2240.00
    t004    12              2             6       all six   2340.00
    t005    12              0             6       all six   2190.00
    t006    12              1             6       all six   2050.00
    (one order per status for each trader, 17 order events per trader.)
    For any other size call expected_counts() / expected_trader_totals().

Idempotent: every message is looked up by (conversation, text marker), every
order by its source message, so a second run creates nothing.
Orders carry internal_note == MARK, which is how verify and reset find them.
"""

from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from chat.models import (
    Conversation,
    ConversationParticipant,
    ConversationProductInterest,
    Message,
)
from chat.services import find_conversation, send_message, start_conversation
from orders.constants import OrderEventType, OrderStatus
from orders.models import Order, OrderEvent
from orders.services import (
    change_order_status,
    compute_total,
    create_order_from_chat,
)
from products.models import Product

User = get_user_model()

MARK = "[demo-commerce]"
STATUSES = (
    OrderStatus.PENDING.value,
    OrderStatus.CONFIRMED.value,
    OrderStatus.PROCESSING.value,
    OrderStatus.SHIPPED.value,
    OrderStatus.DELIVERED.value,
    OrderStatus.CANCELLED.value,
)
STEPS = {
    "pending": (),
    "confirmed": ("confirmed",),
    "processing": ("confirmed", "processing"),
    "shipped": ("confirmed", "processing", "shipped"),
    "delivered": ("confirmed", "processing", "shipped", "delivered"),
    "cancelled": ("cancelled",),
}
MIN_CONV, MIN_START, MIN_REPLY, MIN_PRODUCT = 0, 1, 2, 3
MIN_ORDER, MIN_EVENT0, LAST_MINUTE = 10, 11, 15
MIN_CUSTOMERS_FOR_ALL_STATUSES = 24


def planned_actions(traders, customers):
    """Yield (kind, a, j): ("customer_chat", i, j) or ("trader_chat", k, j)."""
    for j in range(1, traders + 1):
        for i in range(1, customers + 1):
            if (i + j) % 2 == 0:
                yield ("customer_chat", i, j)
        for k in range(1, j):
            if (k + j) % 5 == 0:
                yield ("trader_chat", k, j)


def order_plan(i, j):
    """(quantity, unit_price, status) of the order of chat (i, j), or None."""
    s = i + j
    if s % 2 != 0 or s % 4 == 0:
        return None
    quantity = (s % 5) + 1
    price = Decimal(100 + 10 * ((i * j) % 9))
    return quantity, price, STATUSES[(s // 4) % 6]


def expected_counts(traders, customers):
    out = {
        "conversations": 0,
        "customer_conversations": 0,
        "trader_conversations": 0,
        "messages": 0,
        "orders": 0,
        "order_events": 0,
    }
    for kind, a, j in planned_actions(traders, customers):
        out["conversations"] += 1
        if kind == "trader_chat":
            out["trader_conversations"] += 1
            out["messages"] += 2
            continue
        out["customer_conversations"] += 1
        out["messages"] += 3
        plan = order_plan(a, j)
        if plan is not None:
            out["orders"] += 1
            out["order_events"] += 1 + len(STEPS[plan[2]])
    return out


def expected_trader_totals(traders, customers):
    """{j: {"orders": n, "total": Decimal, "by_status": {status: n}}}."""
    out = {
        j: {"orders": 0, "total": Decimal("0.00"), "by_status": {s: 0 for s in STATUSES}}
        for j in range(1, traders + 1)
    }
    for kind, a, j in planned_actions(traders, customers):
        plan = order_plan(a, j) if kind == "customer_chat" else None
        if plan is None:
            continue
        quantity, price, status = plan
        out[j]["orders"] += 1
        out[j]["total"] += compute_total(quantity, price)
        out[j]["by_status"][status] += 1
    return out


def commerce_base(a, j, now):
    today = now.astimezone(dt_timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    base = today - timedelta(days=(a * 5 + j * 3) % 30) + timedelta(hours=(a + j) % 24)
    if base + timedelta(minutes=LAST_MINUTE) > now:
        base -= timedelta(days=1)
    return base


def _username(prefix, n):
    return f"demo_{prefix}{n:03d}"


def _load_users(prefix, count):
    names = [_username(prefix, n) for n in range(1, count + 1)]
    found = {u.username: u for u in User.objects.filter(username__in=names)}
    missing = [n for n in names if n not in found]
    if missing:
        raise CommandError(
            f"{len(missing)} demo users are missing (first: {missing[0]}). "
            "Seed the traders and customers first."
        )
    return [found[n] for n in names]


def _demo_product(trader):
    product = (
        Product.objects.filter(business__user=trader, is_active=True)
        .order_by("pk")
        .first()
    )
    if product is None:
        raise CommandError(f"{trader.username} has no active demo product (use --media).")
    return product


def _count(res, key, created):
    res[key][0 if created else 1] += 1


def _stamp(model, pk, ts, **extra):
    model.objects.filter(pk=pk).update(created_at=ts, updated_at=ts, **extra)


def _ensure_message(conversation, sender, text, shared=None):
    message = Message.objects.filter(conversation=conversation, text=text).first()
    if message is not None:
        return message, False
    message = send_message(
        conversation=conversation, sender=sender, text=text, shared_content=shared
    )
    return message, True


def _stamp_order(order_pk, base):
    events = list(OrderEvent.objects.filter(order_id=order_pk).order_by("id"))
    reached = {}
    last = base + timedelta(minutes=MIN_ORDER)
    for n, event in enumerate(events):
        last = base + timedelta(minutes=MIN_EVENT0 + n)
        OrderEvent.objects.filter(pk=event.pk).update(created_at=last)
        if event.to_status:
            reached[event.to_status] = last
    extra = {}
    if "confirmed" in reached:
        extra["confirmed_at"] = reached["confirmed"]
    if "delivered" in reached:
        extra["completed_at"] = reached["delivered"]
    if "cancelled" in reached:
        extra["cancelled_at"] = reached["cancelled"]
    Order.objects.filter(pk=order_pk).update(
        created_at=base + timedelta(minutes=MIN_ORDER), updated_at=last, **extra
    )


def _seed_customer_chat(i, j, customer, trader, product, now, res):
    base = commerce_base(i, j, now)
    tag = f"c{i:03d}-t{j:03d}"
    conv = find_conversation(customer, trader)
    new_conv = conv is None
    if new_conv:
        conv, _ = start_conversation(user=customer, recipient=trader, product=product)
    _count(res, "conversations", new_conv)

    start, c1 = _ensure_message(conv, customer, f"{MARK} {tag} start")
    reply, c2 = _ensure_message(conv, trader, f"{MARK} {tag} reply")
    shared, c3 = _ensure_message(conv, customer, f"{MARK} {tag} product", product)
    for message, created, minute in (
        (start, c1, MIN_START),
        (reply, c2, MIN_REPLY),
        (shared, c3, MIN_PRODUCT),
    ):
        _count(res, "messages", created)
        if created:
            _stamp(Message, message.pk, base + timedelta(minutes=minute))
    if new_conv:
        last = base + timedelta(minutes=MIN_PRODUCT)
        _stamp(Conversation, conv.pk, base)
        Conversation.objects.filter(pk=conv.pk).update(updated_at=last)
        ConversationParticipant.objects.filter(conversation=conv).update(
            created_at=base, updated_at=base
        )
        ConversationProductInterest.objects.filter(conversation=conv).update(
            created_at=base, updated_at=last, first_opened_at=base, last_opened_at=last
        )

    plan = order_plan(i, j)
    if plan is None:
        return
    quantity, price, status = plan
    if Order.objects.filter(source_message=shared).exists():
        _count(res, "orders", False)
        return
    order, _ = create_order_from_chat(
        user=trader,
        conversation_id=conv.pk,
        source_message_id=shared.pk,
        quantity=quantity,
        agreed_unit_price=price,
        customer_note=f"Demo order {tag}",
        internal_note=MARK,
    )
    business = trader.business_profile
    for new_status in STEPS[status]:
        change_order_status(
            order_id=order.pk,
            business=business,
            actor=trader,
            new_status=new_status,
            note=f"Demo: {new_status}",
        )
    _stamp_order(order.pk, base)
    _count(res, "orders", True)


def _seed_trader_chat(k, j, trader_k, trader_j, now, res):
    base = commerce_base(k, j, now)
    tag = f"t{k:03d}-t{j:03d}"
    conv = find_conversation(trader_k, trader_j)
    new_conv = conv is None
    if new_conv:
        conv, _ = start_conversation(user=trader_k, recipient=trader_j)
    _count(res, "conversations", new_conv)
    start, c1 = _ensure_message(conv, trader_k, f"{MARK} {tag} start")
    reply, c2 = _ensure_message(conv, trader_j, f"{MARK} {tag} reply")
    for message, created, minute in ((start, c1, MIN_START), (reply, c2, MIN_REPLY)):
        _count(res, "messages", created)
        if created:
            _stamp(Message, message.pk, base + timedelta(minutes=minute))
    if new_conv:
        _stamp(Conversation, conv.pk, base)
        Conversation.objects.filter(pk=conv.pk).update(
            updated_at=base + timedelta(minutes=MIN_REPLY)
        )
        ConversationParticipant.objects.filter(conversation=conv).update(
            created_at=base, updated_at=base
        )


def seed_commerce(traders, customers):
    """Returns {"conversations"|"messages"|"orders": (created, already_present)}."""
    res = {"conversations": [0, 0], "messages": [0, 0], "orders": [0, 0]}
    if traders > 0:
        t_users = _load_users("t", traders)
        c_users = _load_users("c", customers) if customers > 0 else []
        products = (
            {j: _demo_product(t_users[j - 1]) for j in range(1, traders + 1)}
            if customers > 0
            else {}
        )
        now = timezone.now()
        for kind, a, j in planned_actions(traders, customers):
            with transaction.atomic():
                if kind == "customer_chat":
                    _seed_customer_chat(
                        a, j, c_users[a - 1], t_users[j - 1], products[j], now, res
                    )
                else:
                    _seed_trader_chat(a, j, t_users[a - 1], t_users[j - 1], now, res)
    return {key: tuple(value) for key, value in res.items()}


def _verify_order(problems, tag, plan, shared, trader, customer, conv):
    quantity, price, status = plan
    order = Order.objects.filter(source_message=shared).first()
    if order is None:
        problems.append(f"{tag}: order missing")
        return
    if order.quantity != quantity or order.agreed_unit_price != price:
        problems.append(f"{tag}: quantity/price differ from the formula")
    if order.total_amount != compute_total(order.quantity, order.agreed_unit_price):
        problems.append(f"{tag}: total_amount != quantity * agreed_unit_price")
    if order.total_amount != compute_total(quantity, price):
        problems.append(f"{tag}: total_amount differs from the formula")
    if (
        order.business.user_id != trader.pk
        or order.customer_id != customer.pk
        or order.conversation_id != conv.pk
    ):
        problems.append(f"{tag}: order business/customer/conversation mismatch")
    if order.currency != order.product.currency:
        problems.append(f"{tag}: currency differs from the product currency")
    if order.status != status:
        problems.append(f"{tag}: status {order.status} != {status}")
    events = list(order.events.order_by("id"))
    steps = STEPS[status]
    if len(events) != 1 + len(steps):
        problems.append(f"{tag}: {len(events)} events, expected {1 + len(steps)}")
        return
    first = events[0]
    if first.event_type != OrderEventType.CREATED or first.to_status != "pending":
        problems.append(f"{tag}: first event is not the created event")
    previous = "pending"
    for event, step in zip(events[1:], steps):
        if (
            event.event_type != OrderEventType.STATUS_CHANGED
            or event.from_status != previous
            or event.to_status != step
        ):
            problems.append(f"{tag}: bad status event {event.from_status}->{event.to_status}")
        previous = step
    if events[-1].to_status != order.status:
        problems.append(f"{tag}: last event status != order status")
    stamp = order.created_at
    for event in events:
        if event.created_at <= stamp:
            problems.append(f"{tag}: event {event.pk} is not after the previous row")
            break
        stamp = event.created_at


def verify_commerce(traders, customers):
    """Returns a list of problem strings (empty means OK)."""
    problems = []
    try:
        t_users = _load_users("t", traders)
        c_users = _load_users("c", customers)
    except CommandError as exc:
        return [str(exc)]

    for kind, a, j in planned_actions(traders, customers):
        trader = t_users[j - 1]
        if kind == "customer_chat":
            customer, tag = c_users[a - 1], f"c{a:03d}-t{j:03d}"
            conv = find_conversation(customer, trader)
            senders = (("start", customer), ("reply", trader), ("product", customer))
        else:
            customer, tag = t_users[a - 1], f"t{a:03d}-t{j:03d}"
            conv = find_conversation(customer, trader)
            senders = (("start", customer), ("reply", trader))
        if conv is None:
            problems.append(f"{tag}: conversation missing")
            continue
        texts = {m.text: m for m in conv.messages.all()}
        for suffix, sender in senders:
            message = texts.get(f"{MARK} {tag} {suffix}")
            if message is None:
                problems.append(f"{tag}: {suffix} message missing")
            elif message.sender_id != sender.pk:
                problems.append(f"{tag}: {suffix} message has the wrong sender")
        if kind != "customer_chat":
            continue
        if not ConversationProductInterest.objects.filter(
            conversation=conv, customer=customer, business__user=trader
        ).exists():
            problems.append(f"{tag}: product interest missing")
        plan = order_plan(a, j)
        shared = texts.get(f"{MARK} {tag} product")
        if plan is not None and shared is not None:
            _verify_order(problems, tag, plan, shared, trader, customer, conv)

    for j, want in expected_trader_totals(traders, customers).items():
        rows = Order.objects.filter(business__user=t_users[j - 1], internal_note=MARK)
        got = rows.aggregate(n=Count("pk"), total=Sum("total_amount"))
        by_status = {s: 0 for s in STATUSES}
        for status, n in rows.values_list("status").annotate(n=Count("pk")):
            by_status[status] = n
        name = _username("t", j)
        if got["n"] != want["orders"] or (got["total"] or Decimal("0")) != want["total"]:
            problems.append(
                f"{name}: {got['n']} orders / total {got['total']}, expected "
                f"{want['orders']} / {want['total']}"
            )
        if by_status != want["by_status"]:
            problems.append(f"{name}: status mix {by_status} != {want['by_status']}")
        if customers >= MIN_CUSTOMERS_FOR_ALL_STATUSES and 0 in by_status.values():
            problems.append(f"{name}: not all six statuses are present")

    want = expected_counts(traders, customers)
    actual = {
        "conversations": Conversation.objects.filter(messages__text__startswith=MARK)
        .distinct()
        .count(),
        "messages": Message.objects.filter(text__startswith=MARK).count(),
        "orders": Order.objects.filter(internal_note=MARK).count(),
        "order_events": OrderEvent.objects.filter(order__internal_note=MARK).count(),
    }
    for key, value in actual.items():
        if value != want[key]:
            problems.append(f"count {key}: {value} != expected {want[key]}")
    return problems


def reset_commerce():
    """
    Delete all orders and conversations of demo users (username demo_*).
    Orders go first: they PROTECT conversation, message, customer and product.
    OrderEvent rows go with their order (cascade; the collector does not call
    OrderEvent.delete()). Messages, participants and product-interest rows go
    with the conversation (cascade). Returns (orders, conversations) removed.
    """
    ids = list(
        User.objects.filter(username__startswith="demo_").values_list("pk", flat=True)
    )
    if not ids:
        return 0, 0
    orders = Order.objects.filter(Q(customer_id__in=ids) | Q(business__user_id__in=ids))
    order_count = orders.count()
    orders.delete()
    conv_ids = list(
        ConversationParticipant.objects.filter(user_id__in=ids)
        .values_list("conversation_id", flat=True)
        .distinct()
    )
    Conversation.objects.filter(pk__in=conv_ids).delete()
    return order_count, len(conv_ids)
