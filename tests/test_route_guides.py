"""The route guides, published into the blog: every guide arrives as a live
post with its FAQs, photo and country category; only official sources; and
re-running leaves staff edits alone unless asked to refresh."""

import io

import pytest
from django.core.management import CommandError, call_command
from rest_framework.test import APIClient

from apps.blog import route_guides
from apps.blog.models import Post

pytestmark = pytest.mark.django_db

GUIDES = route_guides.load()


def seed(*args):
    call_command("seed_route_guides", *args, stdout=io.StringIO())


def test_every_guide_cites_only_official_sources():
    assert {
        g["slug"]: route_guides.unofficial_sources(g) for g in GUIDES if route_guides.unofficial_sources(g)
    } == {}


def test_every_guide_has_its_own_photo_and_a_description_of_it():
    photos = [g["hero_image_url"] for g in GUIDES]
    assert all(photos) and len(set(photos)) == len(GUIDES)
    assert all(g["hero_alt"].strip() for g in GUIDES)


def test_seeding_publishes_every_guide_with_its_faqs(superadmin):
    seed()
    assert Post.objects.live().count() == len(GUIDES)
    guide = next(g for g in GUIDES if g["slug"] == "germany-ausbildung-visa-from-nigeria")
    post = Post.objects.get(slug=guide["slug"])
    assert post.category.slug == "germany"
    assert post.faqs.count() == len(guide["faqs"])
    assert set(post.tags.values_list("slug", flat=True)) == {"route-guide", "featured"}
    assert post.hero_image_url == guide["hero_image_url"]
    assert "<table>" in post.body_html  # the costs table
    assert [h["text"] for h in post.toc if h["level"] == 2][:2] == ["At a glance", "Step-by-step procedure"]
    assert "Official sources" in [h["text"] for h in post.toc]


def test_the_public_api_serves_them(superadmin):
    seed()
    client = APIClient()
    listing = client.get("/api/blog/posts/?tag=route-guide&page_size=100").json()
    assert listing["count"] == len(GUIDES)
    detail = client.get("/api/blog/posts/uk-skilled-worker-visa-from-nigeria/").json()
    assert detail["hero_image"].startswith("https://images.unsplash.com/")
    assert detail["category"]["slug"] == "united-kingdom"
    assert detail["faqs"]


def test_rerunning_leaves_staff_edits_alone_unless_updating(superadmin):
    seed()
    post = Post.objects.get(slug=GUIDES[0]["slug"])
    post.title = "Edited by staff"
    post.save()
    seed()
    assert Post.objects.get(pk=post.pk).title == "Edited by staff"
    seed("--update")
    assert Post.objects.get(pk=post.pk).title == GUIDES[0]["title"]
    assert Post.objects.count() == len(GUIDES)


def test_a_guide_with_an_unofficial_source_is_refused(superadmin, monkeypatch):
    bad = [
        {**GUIDES[0], "sources": [{"name": "A blog", "publisher": "Someone", "url": "https://example.com/x"}]}
    ]
    monkeypatch.setattr(route_guides, "load", lambda: bad)
    with pytest.raises(CommandError, match="non-official"):
        seed()
    assert Post.objects.count() == 0
