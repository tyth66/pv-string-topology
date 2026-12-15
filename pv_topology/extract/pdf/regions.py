"""Name PDF extraction regions in the original display frame."""


def pdf_regions(config):
    counters, regions = {}, []
    for region in config["regions"]:
        page = region["page"]
        counters[page] = counters.get(page, 0) + 1
        regions.append({**region, "region_id": region.get("region_id") or f"P{page}-R{counters[page]}"})
    return regions
