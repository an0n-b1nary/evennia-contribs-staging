# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Public Lore topics, including directly linked active regions."""

from typing import ClassVar

from django.apps import apps
from django.conf import settings

from evennia_links.notices import ActorRef, NoticeAction, RenderedNotice
from evennia_links.topic_providers import TagTopicProvider
from evennia_links.topic_schema import topic_models_colocated
from evennia_links.topic_writers import catalog_names, changed_name, guard_save
from evennia_links.topics import Evidence, TopicProviderUnavailable, make_topic, subject_for
from evennia_lore.models import LoreEntry, LoreRegionLink


def region_model():
    try:
        return apps.get_model(
            getattr(settings, "LORE_REGIONS_APP_LABEL", "evennia_regions"), "Region"
        )
    except LookupError:
        return None


class LoreTopics(TagTopicProvider):
    major_filter: ClassVar = {"is_major": True}
    watched = ("status", "is_archived")
    author_field = "author"

    def register(self):
        super().register()
        guard_save(LoreRegionLink, self.capture_links, fields=("entry", "entry_id", "region_id"))
        region = region_model()
        if region is not None:
            guard_save(
                region,
                self.capture_regions,
                fields=("is_archived",),
                skip_capture=lambda instance, using, kwargs: changed_name(
                    instance,
                    using,
                    kwargs,
                    qualification_field="is_archived",
                    qualified_value=False,
                ),
            )

    def items(self, using):
        return super().items(using).filter(status=LoreEntry.Status.PUBLISHED, is_archived=False)

    def catalog(self, sender, using, **kwargs):
        result = super().catalog(sender, using, **kwargs)
        region = region_model()
        if region is not None and topic_models_colocated(using, region, LoreEntry, LoreRegionLink):
            names = (
                region.objects.using(using).filter(is_archived=False).values_list("name", flat=True)
            )
            result[self.provider_key].extend(catalog_names("region", names))
        return result

    def capture(self, using, ids):
        ids = tuple(ids)
        yield from super().capture(using, ids)
        yield from self.region_paths(
            using, LoreRegionLink.objects.using(using).filter(entry_id__in=ids)
        )

    def capture_regions(self, using, ids):
        return self.region_paths(
            using, LoreRegionLink.objects.using(using).filter(region_id__in=ids)
        )

    def capture_links(self, using, ids):
        return self.region_paths(using, LoreRegionLink.objects.using(using).filter(pk__in=ids))

    def region_paths(self, using, links):
        return (path for path, _ in self._region_paths(using, links))

    def _region_paths(self, using, links):
        region = region_model()
        if region is None or not topic_models_colocated(using, region, LoreEntry, LoreRegionLink):
            return
        for link in links.select_related("entry").filter(
            entry__status=LoreEntry.Status.PUBLISHED, entry__is_archived=False
        ):
            target = (
                region.objects.using(using).filter(pk=link.region_id, is_archived=False).first()
            )
            entry = link.entry
            if target is None or not entry.author_id or not link.created_by_id:
                continue
            try:
                topic = make_topic("region", target.name).key
            except ValueError:
                continue
            actors = tuple(
                ActorRef("character", pk)
                for pk in sorted({link.entry.author_id, link.created_by_id})
            )
            yield (
                Evidence(
                    self.provider_key,
                    topic,
                    subject_for(link.entry),
                    (link.entry_id, link.pk, target.pk),
                    actors,
                    anchors=(
                        link.created_at.isoformat(),
                        region._meta.label_lower,
                        target.created_at.isoformat(),
                        str(link.created_by_id),
                        str(entry.author_id),
                    ),
                ),
                entry,
            )

    def resolve(self, sender, evidence, context, using, **kwargs):
        if evidence.topic.namespace == "tag":
            return super().resolve(sender, evidence, context, using, **kwargs)
        region = region_model()
        if region is None or not topic_models_colocated(using, region, LoreEntry, LoreRegionLink):
            raise TopicProviderUnavailable(self.provider_key)
        entry_id, link_id, region_id = evidence.refs
        links = LoreRegionLink.objects.using(using).filter(
            pk=link_id, entry_id=entry_id, region_id=region_id
        )
        for current, entry in self._region_paths(using, links):
            if current == evidence:
                return self.render_item(entry, context)
        return None

    def render_item(self, item, context):
        return RenderedNotice(
            f"{item.title}. {item.summary}" if item.summary else item.title,
            (NoticeAction("Read Lore", command=f"+lore/read #{item.entry_number}"),),
        )


def register():
    LoreTopics(LoreEntry).register()
