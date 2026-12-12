"""Name PDF extraction regions in the original display frame."""


def pdf_regions(config):
    return [{**region, "region_id": f"P{region['page']}R{i}"}
            for i, region in enumerate(config["regions"], 1)]
