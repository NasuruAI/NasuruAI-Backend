"""Publish the route guides as blog posts.

Idempotent: a guide whose slug already exists is left alone (staff may have
edited it), unless ``--update`` is passed, which rewrites it from the content
file. Run by hand on the server, like the other seed commands.

    python manage.py seed_route_guides            # add the missing guides
    python manage.py seed_route_guides --update   # also refresh existing ones
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import User
from apps.blog import ai, route_guides
from apps.blog.models import Category, Post, PostFaq, Tag


class Command(BaseCommand):
    help = "Publish the route guides (UK, Germany, Canada, US) as blog posts."

    def add_arguments(self, parser):
        parser.add_argument("--author", default="", help="Email of the staff user to credit.")
        parser.add_argument(
            "--update", action="store_true", help="Rewrite guides that already exist from the content file."
        )

    def handle(self, *args, **options):
        guides = route_guides.load()
        author = self._resolve_author(options["author"])

        # Refuse before writing anything.
        for guide in guides:
            if bad := route_guides.unofficial_sources(guide):
                raise CommandError(f"{guide['slug']} cites non-official sources: {', '.join(bad)}")
            review = ai.review_flags(route_guides.to_markdown(guide))
            # A guide that quotes "guaranteed" to warn against it carries a written
            # reason, the same escape hatch the blog editor offers.
            if not review.ok and not guide.get("style_override_reason"):
                raise CommandError(
                    f"{guide['slug']} breaks the house style:\n"
                    + "\n".join(f"  - {f.why} → {f.excerpt}" for f in review.flags)
                )

        with transaction.atomic():
            categories = {
                code: Category.objects.get_or_create(
                    slug=slug, defaults={"name": name, "description": description, "display_order": order}
                )[0]
                for code, (name, slug, description, order) in route_guides.COUNTRIES.items()
            }
            guide_tag = Tag.objects.get_or_create(name=route_guides.ROUTE_GUIDE_TAG)[0]
            featured_tag = Tag.objects.get_or_create(name=route_guides.FEATURED_TAG)[0]

            created = updated = skipped = 0
            for guide in guides:
                post = Post.objects.filter(slug=guide["slug"]).first()
                if post and not options["update"]:
                    skipped += 1
                    continue
                is_new = post is None
                post = post or Post(slug=guide["slug"])
                post.title = guide["title"]
                post.excerpt = guide["excerpt"]
                post.body = route_guides.to_markdown(guide)
                post.category = categories[guide["country"]]
                post.author = post.author or author
                post.meta_title = guide["title"][:70]
                post.meta_description = guide["description"][:180]
                post.focus_keyword = (guide["keywords"] or [""])[0][:120]
                post.hero_image_url = guide.get("hero_image_url") or ""
                post.hero_alt = guide.get("hero_alt", "") if post.hero_image_url else ""
                post.style_override_reason = guide.get("style_override_reason", "")
                post.ai_involvement = Post.AiInvolvement.NONE
                post.status = Post.Status.PUBLISHED
                post.published_by = post.published_by or author
                post.published_at = post.published_at or route_guides.published_at(guide)
                post.save()

                post.tags.set([guide_tag, featured_tag] if guide.get("featured") else [guide_tag])
                post.faqs.all().delete()
                PostFaq.objects.bulk_create(
                    PostFaq(post=post, question=faq["question"], answer=faq["answer"], display_order=order)
                    for order, faq in enumerate(guide["faqs"], start=1)
                )
                if is_new:
                    created += 1
                else:
                    updated += 1
                self.stdout.write(f"  {'added  ' if is_new else 'updated'}  {post.slug}")

        self.stdout.write(
            self.style.SUCCESS(f"{created} added, {updated} updated, {skipped} left as they were.")
        )

    def _resolve_author(self, email: str) -> User:
        if email:
            try:
                return User.objects.get(email=email)
            except User.DoesNotExist as exc:
                raise CommandError(f"No user with the email {email}.") from exc
        author = User.objects.filter(role=User.Role.SUPERADMIN).order_by("created_at").first()
        if author is None:
            raise CommandError("No superadmin to credit. Create one, or pass --author.")
        return author
