"""Store the network name of ZeroTier VPNs created before it was preserved."""

from django.db import migrations

from ...migrations import get_swapped_model
from . import resolve_config

BATCH_SIZE = 100


def backfill_zerotier_network_name(apps, schema_editor):
    Vpn = get_swapped_model(apps, "config", "Vpn")
    queryset = Vpn.objects.using(schema_editor.connection.alias)
    updated_vpns = []
    # The name was sent to ZeroTier on every save, hence
    # Vpn.name still matches the name of the ZeroTier network
    for vpn in (
        queryset.filter(backend__icontains="zerotier")
        .only("name", "config")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        config = resolve_config(vpn.config)
        networks = config.get("zerotier")
        if (
            not isinstance(networks, list)
            or not networks
            or not isinstance(networks[0], dict)
            or networks[0].get("name")
        ):
            continue
        networks[0]["name"] = vpn.name
        vpn.config = config
        updated_vpns.append(vpn)
        if len(updated_vpns) >= BATCH_SIZE:
            queryset.bulk_update(updated_vpns, ["config"])
            updated_vpns = []
    if updated_vpns:
        queryset.bulk_update(updated_vpns, ["config"])


class Migration(migrations.Migration):
    dependencies = [("config", "0067_recalculate_checksums")]

    operations = [
        migrations.RunPython(
            backfill_zerotier_network_name, reverse_code=migrations.RunPython.noop
        )
    ]
