"""Adapt existing CAD region manifests to the station merger."""

from pv_topology.topology.merge import merge_manifests
from pv_topology.extract.region_extraction import locate_objects


def merge_cad_regions(regions, manifests):
    manifests = list(manifests)
    for region, manifest in zip(regions, manifests, strict=True):
        locate_objects(manifest, {"source_id": "main", "unit_id": region["layout"], **region})
    return merge_manifests(manifests)[0]
