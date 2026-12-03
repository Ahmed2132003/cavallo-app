from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase

from businesses.services import create_business_profile
from content.models import Post, PostImage, Reel
from django.contrib.auth import get_user_model
from moderation.models import ModerationQueue

User = get_user_model()


class TestPostModel(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="model-test@example.com",
            email="model-test@example.com",
            password="testpass123",
            account_type="business",
        )
        self.business = create_business_profile(
            user=self.user,
            business_name="Model Test Trader",
            business_type="trader",
            country="EG",
            city="Ismailia",
        )

    def test_new_post_defaults_to_pending_review(self):
        post = Post.objects.create(business=self.business, caption="hi")
        self.assertEqual(post.status, "pending_review")

    def test_creating_post_creates_exactly_one_moderation_queue_row(self):
        post = Post.objects.create(business=self.business, caption="hi")
        count = ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.id,
        ).count()
        self.assertEqual(count, 1)

    def test_editing_post_does_not_create_additional_queue_rows(self):
        post = Post.objects.create(business=self.business, caption="hi")
        post.caption = "edited"
        post.save()
        post.caption = "edited again"
        post.save()
        count = ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.id,
        ).count()
        self.assertEqual(count, 1)

    def test_get_moderation_preview_returns_real_data(self):
        post = Post.objects.create(
            business=self.business, caption="a real caption here"
        )
        preview = post.get_moderation_preview()
        self.assertEqual(
            preview, {"preview_text": "a real caption here", "preview_image_url": None}
        )

    def test_get_moderation_preview_truncates_long_caption(self):
        long_caption = "x" * 300
        post = Post.objects.create(business=self.business, caption=long_caption)
        preview = post.get_moderation_preview()
        self.assertEqual(len(preview["preview_text"]), 200)


class TestReelModel(TestCase):
    """
    Part P-042. The two tests that matter most here are
    `test_creating_reel_does_not_create_a_moderation_queue_row` and
    `test_editing_reel_still_does_not_create_a_queue_row` — they are the
    model-level proof of the whole point of this part: a Reel must NOT
    enter moderation on creation, unlike Post. The Celery-task side
    (creating the queue row once processing_status == "ready") is
    exercised separately once content/tasks.py exists.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            username="reel-model-test@example.com",
            email="reel-model-test@example.com",
            password="testpass123",
            account_type="business",
        )
        self.business = create_business_profile(
            user=self.user,
            business_name="Model Test Trader (Reel)",
            business_type="trader",
            country="EG",
            city="Ismailia",
        )

    def _make_reel(self, **kwargs):
        kwargs.setdefault("business", self.business)
        kwargs.setdefault("caption", "hi")
        kwargs.setdefault(
            "video",
            SimpleUploadedFile(
                "raw.mp4", b"not-a-real-video-just-bytes", content_type="video/mp4"
            ),
        )
        return Reel.objects.create(**kwargs)

    def test_new_reel_defaults_to_processing_status_uploaded(self):
        reel = self._make_reel()
        self.assertEqual(reel.processing_status, Reel.ProcessingStatus.UPLOADED)

    def test_new_reel_defaults_to_pending_review_moderation_status(self):
        # Moderatable's own status field default must be completely
        # unaffected by the deferred-enqueue hook — only the QUEUE side
        # effect is deferred, not the content's own status value.
        reel = self._make_reel()
        self.assertEqual(reel.status, "pending_review")

    def test_creating_reel_does_not_create_a_moderation_queue_row(self):
        reel = self._make_reel()
        count = ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(Reel),
            object_id=reel.id,
        ).count()
        self.assertEqual(count, 0)

    def test_editing_reel_still_does_not_create_a_queue_row(self):
        reel = self._make_reel()
        reel.caption = "edited"
        reel.save()
        reel.processing_status = Reel.ProcessingStatus.PROCESSING
        reel.save()
        count = ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(Reel),
            object_id=reel.id,
        ).count()
        self.assertEqual(count, 0)

    def test_get_moderation_preview_returns_real_data_with_no_thumbnail_yet(self):
        reel = self._make_reel(caption="a real caption here")
        preview = reel.get_moderation_preview()
        self.assertEqual(
            preview, {"preview_text": "a real caption here", "preview_image_url": None}
        )

    def test_get_moderation_preview_uses_real_thumbnail_url_once_set(self):
        reel = self._make_reel(caption="a real caption here")
        reel.thumbnail = SimpleUploadedFile(
            "thumb.jpg", b"not-a-real-jpeg", content_type="image/jpeg"
        )
        reel.save()
        preview = reel.get_moderation_preview()
        self.assertEqual(preview["preview_text"], "a real caption here")
        self.assertIn("thumb", preview["preview_image_url"])

    def test_get_moderation_preview_truncates_long_caption(self):
        long_caption = "x" * 300
        reel = self._make_reel(caption=long_caption)
        preview = reel.get_moderation_preview()
        self.assertEqual(len(preview["preview_text"]), 200)


class TestPostImageModel(TestCase):
    """IM1. File names are plain strings: no upload is needed here."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="postimage-test@example.com",
            email="postimage-test@example.com",
            password="testpass123",
            account_type="business",
        )
        self.business = create_business_profile(
            user=self.user,
            business_name="PostImage Test Trader",
            business_type="trader",
            country="EG",
            city="Ismailia",
        )
        self.post = Post.objects.create(business=self.business, caption="hi")

    def _image(self, position, post=None, name=None):
        return PostImage.objects.create(
            post=post or self.post,
            file=f"posts/{name or position}.png",
            position=position,
        )

    def test_str_and_business_id_property(self):
        image = self._image(3)
        self.assertEqual(
            str(image), f"PostImage({image.pk}) post={self.post.pk} pos=3"
        )
        self.assertEqual(image.business_id, self.business.pk)

    def test_images_are_ordered_by_position_then_id(self):
        self._image(1)
        self._image(0)
        self.assertEqual([i.position for i in self.post.images.all()], [0, 1])

    def test_position_is_unique_per_post(self):
        self._image(0)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._image(0, name="other")

    def test_same_position_is_allowed_on_another_post(self):
        other = Post.objects.create(business=self.business, caption="other")
        self._image(0)
        self._image(0, post=other)
        self.assertEqual(PostImage.objects.filter(position=0).count(), 2)

    def test_soft_delete_hides_the_row_and_frees_the_position(self):
        image = self._image(0)
        image.delete()

        self.assertFalse(PostImage.objects.filter(pk=image.pk).exists())
        self.assertTrue(PostImage.all_objects.get(pk=image.pk).is_deleted)
        self._image(0, name="again")
        self.assertEqual(self.post.images.count(), 1)

    def test_soft_deleting_the_post_soft_deletes_its_images(self):
        self._image(0)
        self._image(1)

        self.post.delete()

        rows = PostImage.all_objects.filter(post=self.post)
        self.assertEqual(rows.count(), 2)
        self.assertTrue(all(row.is_deleted for row in rows))

    def test_hard_deleting_the_post_removes_its_images(self):
        self._image(0)

        self.post.hard_delete()

        self.assertEqual(PostImage.all_objects.count(), 0)
