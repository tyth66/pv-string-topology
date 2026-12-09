"""Rename physical string identifiers inside nested issue records."""


def rename_issue_ids(value, renamed):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key == "string_id" and isinstance(item, str):
                result[key] = renamed.get(item, item)
            elif key == "candidate_string_ids" and isinstance(item, list):
                result[key] = [renamed.get(entry, entry) if isinstance(entry, str) else entry for entry in item]
            elif key == "original_string_id":
                result[key] = item
            else:
                result[key] = rename_issue_ids(item, renamed)
        return result
    if isinstance(value, list):
        return [rename_issue_ids(item, renamed) for item in value]
    return value
