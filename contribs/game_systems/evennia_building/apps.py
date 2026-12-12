from django.apps import AppConfig, apps


class BuildingConfig(AppConfig):
    name = "evennia_building"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from django.db.models.signals import post_migrate
        from evennia.server.signals import SIGNAL_TYPED_OBJECT_POST_RENAME

        from .doors import follow_renames
        from .map_nesting import reconcile_after_upgrade
        from .migrations._nesting_upgrade import complete_nesting
        from .runtime import register

        register()
        post_migrate.connect(
            complete_nesting, sender=self, dispatch_uid="building.initialize_map_nesting"
        )
        # After complete_nesting, so Maps ownership reflects the attached spaces.
        post_migrate.connect(
            reconcile_after_upgrade, sender=self, dispatch_uid="building.reconcile_inward"
        )
        SIGNAL_TYPED_OBJECT_POST_RENAME.connect(
            follow_renames, dispatch_uid="building.destination_names", weak=False
        )
        if apps.is_installed("evennia_maps"):
            from evennia_maps.signals import collect_tile_overlays

            from .overlays import provide

            collect_tile_overlays.connect(
                provide, dispatch_uid="building.maps.frontier", weak=False
            )
        if apps.is_installed("evennia_regions"):
            from evennia_links import connect_soft_ref_cleanup

            from .models import RegionBuildPolicy

            connect_soft_ref_cleanup(
                apps.get_model("evennia_regions", "Region"), RegionBuildPolicy, "region_id"
            )
        if apps.is_installed("evennia_jobs"):
            from . import jobs

            jobs.connect()
