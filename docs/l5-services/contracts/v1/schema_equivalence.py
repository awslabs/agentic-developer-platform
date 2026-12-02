"""Test-only semantic comparison of canonical and packed L5 MCP schemas.

This helper is independent of the generator and never validates runtime data.
It recognizes only the two proven equivalent encodings used by the catalogue;
actual accepted/rejected fixtures must still pass a JSON Schema validator.
"""

from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


MAPS = {'$defs', 'definitions', 'properties', 'patternProperties', 'dependentSchemas'}
SINGLES = {'additionalProperties', 'unevaluatedProperties', 'propertyNames', 'items',
           'contains', 'unevaluatedItems', 'contentSchema', 'not', 'if', 'then', 'else'}
SEQUENCES = {'allOf', 'anyOf', 'oneOf', 'prefixItems'}


def expanded_mcp_schema(schema, *, references=None):
    """Expand actual schema refs with the standards resolver, preserving literals.

    Current canonical contracts are acyclic. Ref-sibling conjunctions are kept
    explicit so we never silently overwrite a sibling constraint while reviewing.
    Anchors/definition registries only identify reference targets and are omitted
    from the expanded comparison. Every reachable and retained definition is
    separately resolved and expanded to reject dangling references.
    """
    resource = Resource.from_contents(schema, default_specification=DRAFT202012)
    resolver = Registry().with_resource('urn:adp:review:root', resource).resolver('urn:adp:review:root')
    memo = {}
    references = set() if references is None else references

    def visit(node, active=frozenset()):
        if not isinstance(node, dict):
            return node
        reference = node.get('$ref')
        target = None
        if reference is not None:
            assert isinstance(reference, str) and reference.startswith('#'), reference
            references.add(reference)
            assert reference not in active, ('canonical cycle', reference)
            if reference not in memo:
                memo[reference] = visit(resolver.lookup(reference).contents, active | {reference})
            target = memo[reference]
        result = {}
        for keyword, value in node.items():
            if keyword in {'$ref', '$defs', 'definitions', '$anchor'}:
                continue
            if keyword in MAPS:
                result[keyword] = {name: visit(child, active) for name, child in value.items()}
            elif keyword in SINGLES:
                result[keyword] = visit(value, active)
            elif keyword in SEQUENCES:
                result[keyword] = [visit(child, active) for child in value]
            else:
                # Includes const/enum/default/examples and arbitrary annotations.
                result[keyword] = value
        if (result.get("type") == "string" and result.get("enum")
                and all(isinstance(item, str) for item in result["enum"])):
            result.pop("type")
        properties, required = result.get("properties", {}), result.get("required", [])
        if (result.get("type") == "object" and result.get("additionalProperties") is False
                and properties and not result.get("patternProperties")
                and len(required) == len(properties) and set(required) == set(properties)):
            result.pop("required")
            result["minProperties"] = max(len(properties), result.get("minProperties", 0))
        if reference is None:
            return result
        if not result:
            return target
        return {'$review_ref_conjunction': [target, result]}

    result = visit(schema)
    for definition in schema.get('$defs', {}).values():
        visit(definition)
    return result, len(references)
