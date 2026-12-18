"""Small UID station projections for scoring tests."""


def station_prediction(centers, strings, *, y=0):
    series, links = [], []
    devices = {"inverters": [], "mppts": [], "terminals": []}
    for uid, members, inverter, mppt, terminal in strings:
        series.append(dict(string_uid=uid, module_uids=members, ordered_module_uids=members.copy(),
                           order={"status": "confirmed"}, confirmed_segments=[]))
        link = {"string_uid": uid}
        key = ""
        for level, code in (("inverter", inverter), ("mppt", mppt), ("terminal", terminal)):
            key += f"/{level}-{code}"
            device = dict(uid=key, original_code=code)
            if device not in devices[level + "s"]:
                devices[level + "s"].append(device)
            link[level] = dict(status="confirmed", target_uid=key)
        links.append(link)
    return dict(modules=[dict(uid=k, geometry={"center": [x, y]}) for k, x in centers.items()],
                strings=[dict(uid=row["string_uid"]) for row in series],
                relations=dict(series=series, string_connections=links), **devices)
