"""Map the frozen #7299 requirement fixture contract to immutable lineage v2."""

from .source import check, envelope, reference


def normalize(document, *, tenant_id, project_id, source_connection_id):
    check(document, "requirements", tenant_id=tenant_id, project_id=project_id,
          source_connection_id=source_connection_id)
    story = document["story"]
    revision = document["source_revision"]
    record = {**envelope(document, "story_revision", story["id"], revision),
              "title": story["title"], "brief": story["brief"], "source_url": story["source_url"],
              "source_updated_at": story["updated_at"], "source_action": "reconciled",
              "story_state": story["state"], "source_snapshot": story["snapshot"],
              "criteria_extraction_status": "complete"}
    parent = {**envelope(document, "coverage_definition", f'{story["id"]}/requirements', revision),
              "definition_kind": "module", "name": story["title"],
              "parent_ref": None, "action": None, "expected_result": None}
    records = [record, parent]
    keys = set()
    scenario_keys = set()
    for criterion in document["criteria"]:
        if criterion["key"] in keys:
            raise ValueError("duplicate criterion key")
        keys.add(criterion["key"])
        item = {**envelope(document, "acceptance_criterion", f'{story["id"]}/{criterion["key"]}', revision),
                "story_ref": reference(record), "criterion_key": criterion["key"],
                "text": criterion["text"], "lifecycle_status": "active"}
        records.append(item)
        for scenario in criterion["scenarios"]:
            if scenario["key"] in scenario_keys:
                raise ValueError("duplicate scenario key")
            scenario_keys.add(scenario["key"])
            definition = {**envelope(document, "coverage_definition", f'{story["id"]}/{scenario["key"]}', revision),
                          "definition_kind": "scenario", "name": scenario["name"],
                          "parent_ref": reference(parent), "action": scenario["action"],
                          "expected_result": scenario["expected_result"]}
            records.append(definition)
            records.append({**envelope(document, "coverage_mapping",
                                       f'{item["record_id"]}/{scenario["key"]}', revision),
                            "mapping_kind": "criterion_scenario", "from_ref": reference(item),
                            "to_ref": reference(definition), "lifecycle_status": "active"})
    return records
