import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from django.db.models import F, Max, OuterRef, Prefetch, Subquery
from rest_framework import generics
from businesses.models import BusinessProfile

from chat.consumers import presence_cache_key
from chat.models import Conversation, ConversationParticipant, Message
from chat.models import ConversationProductInterest
from chat.product_interest import (
    record_product_interest,
    record_shared_product_interest,
)
from products.models import Product
from chat.serializers import (
    ConversationListSerializer,
    ConversationSerializer,
    FollowedBusinessSerializer,
    MessageSerializer,
)
from chat.services import ensure_product_intro_message, start_conversation
from chat.tasks import notify_offline_recipient
from core.pagination import StandardCursorPagination
from social.models import Follow

User = get_user_model()
logger = logging.getLogger(__name__)


def _get_conversation_or_404(conversation_id):
    """
    DRF NotFound صراحةً، مش django.shortcuts.get_object_or_404 — طبقًا
    لقاعدة P-038، عشان الـ error envelope يطلع code=NOT_FOUND مش
    الـ ERROR العام. نفس الـ convention المستخدم في
    content/views.py's _get_post_or_404 / _get_reel_or_404.
    """
    conversation = Conversation.objects.filter(pk=conversation_id).first()
    if conversation is None:
        raise NotFound("Conversation not found.")
    return conversation


def _require_participant(conversation_id, user):
    """
    نفس فحص الـ IDOR المستخدم في كل view في الملف ده — مستخدم مسجّل
    دخول لكنه مش ConversationParticipant في الـ conversation المستهدف
    بيترفض بـ 403. مسحوبة لدالة مشتركة هنا لأن MessageSendView
    وMessageFetchSinceView (P-072) بقى عندهم نفس الفحص بالظبط.
    """
    is_participant = ConversationParticipant.objects.filter(
        conversation_id=conversation_id, user=user
    ).exists()
    if not is_participant:
        raise PermissionDenied("You are not a participant of this conversation.")


def _broadcast_message_and_push(conversation_id, message, sender_id):
    """
    Part ORD1 - the best-effort broadcast + offline-push tail of
    MessageSendView (P-068 broadcast, P-072 push), pulled out into one
    helper so the product intro message ConversationStartView posts gets
    exactly the same treatment: the merchant sees it live if the thread is
    open, and gets the usual push when the app is closed.

    The message is already persisted by the caller, so nothing here may
    raise: every failure is logged and swallowed, and the caller's HTTP
    response is unaffected. Returns the serialized message.
    """
    # الحفظ خلص بالفعل ونجح — من هنا لغاية آخر الدالة، أي حاجة
    # تفشل ميرجعش عليها HTTP error ولا يترجع الـ Message تتمسح.
    response_data = MessageSerializer(message).data

    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"conversation_{conversation_id}",
            {
                "type": "chat.message",
                "message": response_data,
            },
        )
    except Exception:
        # عمدًا bare except: أي نوع فشل ممكن يحصل هنا (network,
        # serialization, layer misconfiguration, mocked failure في
        # التيست) هو "broadcast فشل" بالنسبة للـ contract بتاع الـ
        # part ده — والاستجابة الوحيدة المطلوبة هي: سجّل ولا تعمل
        # أي حاجة تانية. الرسالة هتوصل على أي حال في أول fetch أو
        # reconnect للـ conversation (P-072).
        logger.exception(
            "Best-effort WebSocket broadcast failed for "
            "conversation_id=%s message_id=%s; message is already "
            "persisted and the HTTP response is unaffected.",
            conversation_id,
            message.id,
        )

    # Part P-072 — best-effort offline-push dispatch. Runs
    # regardless of whether the broadcast above succeeded or
    # failed (the broadcast's own try/except already swallowed
    # any error), and is itself wrapped the same way: a failure
    # here must never turn the already-successful 201 into an
    # error.
    try:
        recipient_participant = (
            ConversationParticipant.objects.filter(conversation_id=conversation_id)
            .exclude(user_id=sender_id)
            .first()
        )
        if recipient_participant is not None:
            recipient_id = recipient_participant.user_id
            is_recipient_online = (
                cache.get(presence_cache_key(recipient_id)) is not None
            )
            if not is_recipient_online:
                notify_offline_recipient.delay(message.id)
    except Exception:
        logger.exception(
            "Best-effort offline-push dispatch failed for "
            "conversation_id=%s message_id=%s; message is already "
            "persisted and the HTTP response is unaffected.",
            conversation_id,
            message.id,
        )

    return response_data


class ConversationStartView(APIView):
    """
    POST /api/v1/conversations/start/
    Body: {"recipient_id": <int>}   OR   {"business_id": <int>}
          [+ optional "product_id": <int>, only together with business_id]

    Part BI-01: `product_id` (optional) names the product the customer is
    asking about. It must belong to `business_id`, be active and not
    deleted (otherwise 404 "Product not found."); `product_id` with
    `recipient_id` is a 400. It never changes the response shape: the
    conversation is returned exactly as before (201 new / 200 existing,
    never duplicated) and a ConversationProductInterest row is recorded
    (or its last_opened_at moved). Old requests without product_id behave
    as before.

    Resolves to an existing conversation between request.user and the
    recipient if one exists, or creates a new one plus both
    ConversationParticipant rows. No account_type check of any kind —
    any two authenticated accounts can start a conversation, per the
    confirmed any-to-any decision.

    Part P-077 (activating the product screen's "Message Business"
    button): the recipient can alternatively be named by `business_id`
    — the id of a BusinessProfile, the only identifier the public
    product / business APIs expose. The owning user is resolved
    server-side, so a client never needs (and never receives) a
    business owner's internal user id from a public endpoint.
    `recipient_id` behaves exactly as before. Sending both, or
    neither, is a 400.

    A business that does not exist, is soft-deleted, or whose owner
    account is inactive is a 404 "Business not found." — one message
    for all three, so the response does not reveal which it was.

    Part ORD1: with `product_id`, the same call also leaves a
    shared-product message in the conversation, sent by the customer —
    exactly what the product screen's "Message Business" button needs so
    the merchant sees the product and can record the sale from that
    message. It is posted once per (conversation, product): a repeat only
    re-opens the thread, and nothing is posted once that product has an
    order. The response shape is unchanged.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        recipient_id = request.data.get("recipient_id")
        business_id = request.data.get("business_id")

        if recipient_id and business_id:
            return Response(
                {"detail": "Provide either recipient_id or business_id, not both."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not recipient_id and not business_id:
            return Response(
                {"detail": "recipient_id or business_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if business_id:
            try:
                business_pk = int(business_id)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "business_id must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            business = (
                BusinessProfile.objects.select_related("user")
                .filter(pk=business_pk, user__is_active=True)
                .first()
            )
            if business is None:
                return Response(
                    {"detail": "Business not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            recipient = business.user
            if recipient.pk == request.user.pk:
                return Response(
                    {"detail": "Cannot start a conversation with yourself."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            if str(recipient_id) == str(request.user.id):
                return Response(
                    {"detail": "Cannot start a conversation with yourself."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            recipient = User.objects.filter(id=recipient_id).first()
            if recipient is None:
                return Response(
                    {"detail": "Recipient not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        # Part BI-01: optional product the customer is asking about.
        product = None
        raw_product_id = request.data.get("product_id")
        if raw_product_id not in (None, ""):
            if not business_id:
                return Response(
                    {"detail": "product_id requires business_id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                if isinstance(raw_product_id, bool):
                    raise ValueError
                product_pk = int(raw_product_id)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "product_id must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            product = Product.objects.filter(
                pk=product_pk, business=business, is_active=True
            ).first()
            if product is None:
                return Response(
                    {"detail": "Product not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        conversation, created = start_conversation(
            user=request.user, recipient=recipient, product=product
        )

        # Part ORD1: the product the customer tapped "Message Business" on is
        # posted into the thread as a shared-product message, so the merchant
        # sees what the conversation is about and can record the sale from
        # that message (create_order_from_chat only accepts a source message
        # that shares a Product). Nothing is posted twice for the same
        # product, and nothing at all once that product has an order.
        intro_message = ensure_product_intro_message(
            conversation=conversation, customer=request.user, product=product
        )
        if intro_message is not None:
            _broadcast_message_and_push(conversation.id, intro_message, request.user.id)

        return Response(
            ConversationSerializer(conversation).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MessageSendView(APIView):
    """
    POST /api/v1/conversations/<conversation_id>/messages/

    Part P-068 (persistence + best-effort broadcast) + Part P-072
    (best-effort offline-push dispatch, added below the broadcast step).

    من P-072: هذا الـ view دلوقتي بيوصله بس الـ POST requests، عن طريق
    message_collection_view dispatcher تحت في آخر الملف ده — نفس الـ
    pattern المستخدم في social/views.py's comment_collection_view.
    الـ GET requests على نفس الـ URL بتوصل لـ MessageFetchSinceView.

    STEP 1 (PERSISTENCE): بيحفظ Message في Postgres (status='sent' من
    الـ default بتاع الـ Model نفسه) عن طريق ORM call متزامن عادي جوه
    الـ request cycle العادي بتاع Django REST. هذا الحفظ هو الوحيد
    اللي بيحدد نجاح أو فشل الـ HTTP response — أي exception هنا لازم
    يفشل الـ request فعلاً (السلوك الافتراضي، لسه زي ما هو).

    STEP 2 (BROADCAST — best-effort): بعد ما الحفظ يخلص ويتجهز الـ 201
    response، بنحاول channel_layer.group_send() على
    f"conversation_{conversation_id}" — العملية دي ملفوفة في
    try/except خاص بيها لوحدها، بحيث أي فشل فيها (channel layer واقع،
    Redis مش راضي يرد، أو حتى mock بيفشّلها عمدًا في التيست) يتسجّل في
    الـ log ويتم تجاهله تمامًا، وما يأثرش لا على الـ Message المحفوظة
    ولا على الـ 201 response اللي الـ client استلمه بالفعل.

    STEP 3 (OFFLINE PUSH DISPATCH — best-effort, Part P-072): بعد
    محاولة البرودكاست (بغض النظر عن نجاحها)، بنحدد المستلم (المشارك
    التاني في الـ Conversation غير الـ sender) وبنشوف هل هو is_online
    دلوقتي — بنفس presence_cache_key() المستخدم في P-070's
    UserPresenceView، عشان مايتكررش الـ "online:{id}" string literal في
    مكان تالت. لو مش متصل، بنعمل notify_offline_recipient.delay(message.id)
    (P-072). لو متصل، مانعملش حاجة — هو بيستقبل الرسالة live عن طريق
    البرودكاست فعلاً، وأي push هنا هيبقى إزعاج مكرر. الـ dispatch نفسه
    ملفوف في try/except منفصل — نفس فلسفة البرودكاست بالظبط: فشل هنا
    يتسجل ويتجاهل، ومايأثرش على الـ 201 response.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, conversation_id):
        conversation = _get_conversation_or_404(conversation_id)
        _require_participant(conversation_id, request.user)

        serializer = MessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        message = serializer.save(conversation=conversation, sender=request.user)

        # Part BI-01: a customer sharing a Product into a conversation with
        # that product's business records the interest (only if it is not
        # recorded yet). Best-effort, like the broadcast below: the message
        # is already saved and must never turn into an error.
        try:
            record_shared_product_interest(message=message, sender=request.user)
        except Exception:
            logger.exception(
                "Best-effort product-interest recording failed for "
                "conversation_id=%s message_id=%s; message is already "
                "persisted and the HTTP response is unaffected.",
                conversation_id,
                message.id,
            )

        # الحفظ فوق خلص بالفعل ونجح — من هنا لغاية آخر الدالة، أي حاجة
        # تفشل ميرجعش عليها HTTP error ولا يترجع الـ Message تتمسح.
        response_data = _broadcast_message_and_push(
            conversation_id, message, request.user.id
        )

        return Response(response_data, status=status.HTTP_201_CREATED)


class MessageFetchSinceView(APIView):
    """
    GET /api/v1/conversations/<conversation_id>/messages/?since=<message_id>

    Part P-072 — "fetch-unread-on-reconnect": بيرجع كل الـ Messages في
    الـ conversation اللي id بتاعها أكبر من `since` (مرتبة زمنيًا
    تصاعديًا، زي Message.Meta.ordering أصلاً)، عشان reconnecting client
    يقدر يلحّق أي رسالة اتبعتت وقت ما كان offline.

    `since` بيتاخد كـ message id (id__gt) مش كـ timestamp: Message.id
    auto-increment ومرتب فعليًا مع وقت الإنشاء (نفس ordering الموديل)،
    فده أبسط وأنضف من التعامل مع دقة/timezone لـ timestamp، ومطابق
    لصيغة الـ spec ("since={message_id_or_timestamp} — أيهما أنضف").
    لو محتجنا مستقبلًا دعم timestamp كمان، ده تغيير إضافي منفصل مش
    كسر لحاجة موجودة.

    نفس فحص IDOR المستخدم في MessageSendView أعلاه بالظبط
    (_require_participant): مستخدم مش participant في الـ conversation
    بيترفض بـ 403، مش مجرد "مش مسجل دخول". نفس الـ 404 المستخدم في كل
    مكان في الملف ده لـ conversation id مش موجود أصلاً.

    `since` إجباري (query param): طلب من غيره أو بقيمة مش integer
    بيترفض بـ 400 — نفس أسلوب التحقق الصريح المستخدم في feed/views.py
    وsearch/views.py (خطأ 400 واضح، مش 500 غامض).
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, conversation_id):
        _get_conversation_or_404(conversation_id)
        _require_participant(conversation_id, request.user)

        since_raw = request.query_params.get("since")
        if since_raw is None:
            raise ValidationError({"since": "This query parameter is required."})
        try:
            since_id = int(since_raw)
        except ValueError:
            raise ValidationError({"since": "Must be an integer message id."})

        messages = Message.objects.filter(
            conversation_id=conversation_id, id__gt=since_id
        ).prefetch_related("orders")
        serializer = MessageSerializer(messages, many=True)
        return Response(serializer.data)


_message_send_view = MessageSendView.as_view()
_message_fetch_since_view = MessageFetchSinceView.as_view()


class ConversationListView(generics.ListAPIView):
    """
    GET /api/v1/conversations/

    Fills a gap left over from P-066 (the master plan assumed this endpoint
    already existed there; it was never actually built). Documented here as
    a P-066 backfill, not new P-074 scope creep.
    """

    serializer_class = ConversationListSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        last_message_created_at = Subquery(
            Message.objects.filter(conversation=OuterRef("pk"))
            .order_by("-created_at")
            .values("created_at")[:1]
        )
        # P-116A-2: load the other participant's user + both profiles in
        # one extra query for the whole page (instead of 1 + 2 per row).
        other_participants = Prefetch(
            "participants",
            queryset=ConversationParticipant.objects.exclude(user=user).select_related(
                "user", "user__business_profile", "user__customer_profile"
            ),
        )
        return (
            Conversation.objects.filter(participants__user=user)
            .distinct()
            .prefetch_related(other_participants)
            .annotate(last_activity_at=Max(last_message_created_at))
            .order_by(F("last_activity_at").desc(nulls_last=True), "-created_at")
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["request"] = self.request
        return context


class FollowedBusinessListView(generics.ListAPIView):
    """
    GET /api/v1/conversations/following/

    The businesses the current user follows: the candidates offered by
    the mobile "New chat" picker. Each row carries the BusinessProfile id
    (`business_id`), which the client passes straight to
    POST /api/v1/conversations/start/ as `business_id`.

    Excluded: soft-deleted businesses, businesses whose owner account is
    inactive, and the user's own business (a conversation with yourself
    is rejected by ConversationStartView anyway). Newest follow first,
    cursor-paginated like every other list endpoint.
    """

    serializer_class = FollowedBusinessSerializer
    pagination_class = StandardCursorPagination
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return (
            Follow.objects.filter(
                follower=self.request.user,
                business__is_deleted=False,
                business__user__is_active=True,
            )
            .exclude(business__user=self.request.user)
            .select_related("business")
        )


class MessageHistoryView(generics.ListAPIView):
    """
    GET /api/v1/conversations/<conversation_id>/messages/  (no `since` param)

    Paginated initial message-history fetch for opening a thread, newest
    page first (StandardCursorPagination's own convention). The Flutter
    client reverses each page's items before appending to the top of the
    thread — oldest-to-newest is the on-screen order, not the wire order.
    `since`-based fetch (resume-after-away) is untouched — see
    message_collection_view below.
    """

    serializer_class = MessageSerializer
    pagination_class = StandardCursorPagination
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        conversation_id = self.kwargs["conversation_id"]
        conversation = _get_conversation_or_404(conversation_id)
        # NOTE: _require_participant() takes conversation_id (int), not the
        # Conversation instance — matching MessageSendView/MessageFetchSinceView's
        # existing calls above. Passing the object here originally was a bug.
        _require_participant(conversation_id, self.request.user)
        return (
            Message.objects.filter(conversation=conversation)
            .prefetch_related("orders")
            .order_by("-created_at")
        )


@csrf_exempt
def message_collection_view(request, conversation_id):
    if request.method == "GET":
        if "since" in request.GET:
            return MessageFetchSinceView.as_view()(
                request, conversation_id=conversation_id
            )
        return MessageHistoryView.as_view()(request, conversation_id=conversation_id)
    return MessageSendView.as_view()(request, conversation_id=conversation_id)


class UserPresenceView(APIView):
    """
    GET /api/v1/conversations/users/<int:user_id>/presence/

    Part P-070 (STEP 2) -- the REST half of Redis-backed presence.
    Reads the exact same cache key ChatConsumer (chat/consumers.py)
    sets on connect()/heartbeat and clears on disconnect(), via the
    shared presence_cache_key() helper, so the "online:{id}" key
    format can never drift out of sync between the two halves of this
    part -- there is exactly one place that string literal is defined.

    Architecture decision (flagged explicitly, per this project's own
    "don't silently decide, flag it" convention -- see e.g. P-070's
    own spec on last-seen tracking): the Part P-070 spec names this
    endpoint GET /api/v1/users/{id}/presence/, but no `users` app and
    no /api/v1/users/ prefix exist anywhere in config/urls.py. Every
    route this project has ever added that concerns the User model
    itself lives under /api/v1/auth/ (accounts.urls: register/login/
    logout/me/) -- there is no general-purpose "look up any user by
    id" namespace at all, by design, since most of this project's
    IDOR discipline (P-026 onward) has been about NOT exposing other
    users' data behind arbitrary ids. Presence is chat-specific data
    (it exists only because ChatConsumer tracks it) and the requesting
    client that needs it is specifically the Flutter chat screen (per
    the spec's own "checked on-demand by the Flutter chat screen"),
    so this endpoint is routed under chat's own existing prefix
    instead of introducing a brand-new top-level /api/v1/users/
    namespace for a single one-off route:

        GET /api/v1/conversations/users/<int:user_id>/presence/

    Same HTTP method, same response semantics the spec describes
    (does the presence key currently exist), just under the URL
    namespace that actually exists. If a real standalone `users`
    concept is ever introduced later, this route can move under it
    without changing anything else about this part.

    Authorization: IsAuthenticated only -- deliberately NOT restricted
    to "user_id must be a participant of a conversation shared with
    request.user". Flagging this rather than silently deciding it:
    the spec places no such restriction on this check (unlike message
    send/receive, which the WebSocket consumer's connect() already
    scopes to conversation participants), and a bare online/offline
    boolean for a user id that's already discoverable elsewhere (e.g.
    inside ConversationSerializer's own participant_ids, or any
    public business profile id) is a much lower-sensitivity read than
    message content or profile data. Revisit this if a future part
    wants presence hidden from non-contacts.

    404s for a user_id that doesn't exist at all -- via the same
    explicit DRF NotFound convention every other view in this project
    already uses (see _get_conversation_or_404 above) -- rather than
    silently reporting a made-up id as "offline" the same way a real
    but-not-currently-connected user would be reported.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, user_id):
        if not User.objects.filter(id=user_id).exists():
            raise NotFound("User not found.")

        is_online = cache.get(presence_cache_key(user_id)) is not None
        return Response({"user_id": user_id, "is_online": is_online})
