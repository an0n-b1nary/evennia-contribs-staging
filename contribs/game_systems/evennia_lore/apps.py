# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Django AppConfig for evennia_lore."""

from django.apps import AppConfig


class LoreConfig(AppConfig):
    """AppConfig for the evennia_lore contrib."""

    name = "evennia_lore"
    label = "evennia_lore"
    default_auto_field = "django.db.models.BigAutoField"
    verbose_name = "Evennia Lore"

    def ready(self):
        from .integrations import topics

        topics.register()

        from django.apps import apps
        from django.conf import settings

        from evennia_links import connect_soft_ref_cleanup
        from evennia_lore import (
            notices,
            signals,  # noqa: F401 — registers signal objects
        )
        from evennia_lore.models import (
            LoreRegionLink,
            LoreSceneLink,
            PlotLoreLink,
            StoryLoreLink,
        )

        def _app_present(label):
            return apps.is_installed(label) or any(
                cfg.label == label for cfg in apps.get_app_configs()
            )

        # --- notices kept for offline characters arrive at their next puppet ---
        notices.connect()

        if _app_present("evennia_rp_crafting"):
            try:
                from evennia_rp_crafting import signals as crafting_signals
            except ImportError:
                crafting_signals = None
            if all(hasattr(crafting_signals, key) for key in ("collect_facets", "page_read")):
                from evennia_lore.integrations import crafting

                crafting_signals.collect_facets.connect(
                    crafting.provide, dispatch_uid="lore.craft_facets"
                )
                crafting_signals.page_read.connect(crafting.on_read, dispatch_uid="lore.page_read")

        # --- rptracker: register the passive-trickle listener ---
        rptracker_label = getattr(settings, "LORE_RPTRACKER_APP_LABEL", "evennia_rptracker")
        if _app_present(rptracker_label):
            from evennia_links import connect_on_ready
            from evennia_lore.listeners import _on_rp_session_ended
            from evennia_rptracker.signals import rp_session_ended

            connect_on_ready(rp_session_ended, _on_rp_session_ended)

        # --- scenes: cleanup LoreSceneLink.scene_id on Scene hard-delete ---
        scenes_label = getattr(settings, "LORE_SCENES_APP_LABEL", "evennia_scenes")
        if _app_present(scenes_label):
            try:
                Scene = apps.get_model(scenes_label, "Scene")
                connect_soft_ref_cleanup(Scene, LoreSceneLink, "scene_id")
            except Exception:
                pass

        # --- plots: cleanup PlotLoreLink.thread_id on PlotThread hard-delete ---
        plots_label = getattr(settings, "LORE_PLOTS_APP_LABEL", "evennia_plots")
        if _app_present(plots_label):
            try:
                PlotThread = apps.get_model(plots_label, "PlotThread")
                connect_soft_ref_cleanup(PlotThread, PlotLoreLink, "thread_id")
                connect_soft_ref_cleanup(PlotThread, StoryLoreLink, "plot_id")
                StoryThread = apps.get_model(plots_label, "StoryThread")
                connect_soft_ref_cleanup(StoryThread, StoryLoreLink, "story_thread_id")
            except Exception:
                pass
            # Remind whoever concludes a thread that its linked lore is still sealed.
            # The signal module is found through the label's app, so a game using
            # its own plots app under LORE_PLOTS_APP_LABEL is not forced to import
            # evennia_plots; an app without the signal simply gets no reminder.
            from importlib import import_module

            from evennia_lore.listeners import _on_plot_thread_concluded

            try:
                plots_module = apps.get_app_config(plots_label).name
                concluded = import_module(f"{plots_module}.signals").plot_thread_concluded
            except (LookupError, ImportError, AttributeError):
                concluded = None
            if concluded is not None:
                concluded.connect(
                    _on_plot_thread_concluded, dispatch_uid="evennia_lore.sealed_reminder"
                )

        # --- regions: cleanup LoreRegionLink.region_id on Region hard-delete ---
        regions_label = getattr(settings, "LORE_REGIONS_APP_LABEL", "evennia_regions")
        if _app_present(regions_label):
            try:
                Region = apps.get_model(regions_label, "Region")
                connect_soft_ref_cleanup(Region, LoreRegionLink, "region_id")
            except Exception:
                pass

        # --- maps: offer the has_lore tile overlay ---
        maps_label = getattr(settings, "LORE_MAPS_APP_LABEL", "evennia_maps")
        if _app_present(maps_label):
            # Imported inside the branch so a game without the map never
            # imports evennia_maps. dispatch_uid rather than the plain
            # connect_on_ready() helper: this is the wiring evennia_maps'
            # own README documents for providers, and it keeps a reloaded
            # module from registering the receiver twice.
            from evennia_lore.integrations import maps as maps_overlays
            from evennia_maps import signals as maps_signals

            maps_signals.collect_tile_overlays.connect(
                maps_overlays.provide, dispatch_uid="evennia_lore.tile_overlays"
            )
            # The room panel's seam arrived in evennia-maps 0.9; an older map
            # simply has no panel to fill.
            collect_tile_detail = getattr(maps_signals, "collect_tile_detail", None)
            if collect_tile_detail is not None:
                collect_tile_detail.connect(
                    maps_overlays.provide_detail, dispatch_uid="evennia_lore.tile_detail"
                )
