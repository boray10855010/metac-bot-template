"""Candidate method_audit gate shared by praxis/run_experiment.py and praxis/run_freeze_llm.py.

Moved verbatim out of run_experiment.py (PR #3, GPT-012/GPT-013 strict gate) so the freeze-batch runner can use the same
gate without importing forecasting_tools or KeenableSearcher. Stdlib only, no network. Behaviour unchanged.
"""
import json


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


AUDIT_MAX_RAW_CHARS = 4000
AUDIT_FIELDS = ("evidence_limitations", "counterargument", "unit_direction_check", "change_reason")

def audit_field_problems(obj):
    """Return (missing, empty, wrong_type) field lists for a decoded audit object.

    missing:    a required field is absent.
    empty:      present but null, or a string that is blank after strip().
    wrong_type: present, not null, and not a string (number, bool, list, object).
    """
    missing = [f for f in AUDIT_FIELDS if f not in obj]
    empty = [f for f in AUDIT_FIELDS if f in obj and (obj[f] is None or (isinstance(obj[f], str) and not obj[f].strip()))]
    wrong = [f for f in AUDIT_FIELDS if f in obj and obj[f] is not None and not isinstance(obj[f], str)]
    return missing, empty, wrong

def evaluate_method_audit(result):
    """Classify the candidate method_audit without raising.

    Two independent checks are recorded:
    1. Format (method_audit_status / method_audit_format_valid):
         object | json_string_object | wrong_type | missing.
       Only "object" (a JSON object/dict) is format-valid. A JSON-encoded
       object string is format-invalid; a decoded copy is kept in
       method_audit_normalized.
    2. Completeness (method_audit_completeness):
         "complete"   all four AUDIT_FIELDS are present non-empty strings
                      (after strip());
         "incomplete" an object is available but a field is missing, null,
                      blank, or not a string (see method_audit_missing_fields,
                      method_audit_empty_fields, method_audit_wrong_type_fields);
         "n/a"        no object is available to check.
       For json_string_object, completeness is computed on the decoded copy
       for information only.

    method_audit_schema_valid = format "object" AND completeness "complete".
    method_audit_valid is the gate value and equals method_audit_schema_valid;
    {} , all-null, all-blank and partial objects therefore fail the gate.

    method_audit_semantic_verified is always None (unknown): a schema-valid
    audit is NOT evidence that the method was actually executed or that its
    content is true; semantic truth is not checked here.

    Forecast validity is decided elsewhere; audit failures never discard a
    valid forecast and are counted separately from forecast failures.
    """
    def out(status, structured, normalized, issue=None):
        format_valid = status == "object"
        rec = {"method_audit_status": status, "method_audit_format_valid": format_valid,
               "method_audit_structured": structured, "method_audit_normalized": normalized}
        if structured and isinstance(normalized, dict):
            missing, empty, wrong = audit_field_problems(normalized)
            complete = not (missing or empty or wrong)
            rec["method_audit_completeness"] = "complete" if complete else "incomplete"
            rec["method_audit_missing_fields"] = missing
            rec["method_audit_empty_fields"] = empty
            rec["method_audit_wrong_type_fields"] = wrong
        else:
            complete = False
            rec["method_audit_completeness"] = "n/a"
            rec["method_audit_missing_fields"] = None
            rec["method_audit_empty_fields"] = None
            rec["method_audit_wrong_type_fields"] = None
        schema_valid = format_valid and complete
        rec["method_audit_schema_valid"] = schema_valid
        rec["method_audit_valid"] = schema_valid
        rec["method_audit_semantic_verified"] = None
        if format_valid and not complete:
            parts = []
            for label, key in (("missing", "method_audit_missing_fields"), ("empty/null", "method_audit_empty_fields"), ("non-string", "method_audit_wrong_type_fields")):
                if rec[key]:
                    parts.append(label + ": " + ", ".join(rec[key]))
            issue = "incomplete object (" + "; ".join(parts) + "); expected four non-empty string fields; valid forecast retained"
        if issue:
            rec["method_audit_issue"] = issue
        return rec
    if "method_audit" not in result or result["method_audit"] is None:
        return out("missing", False, None, "Candidate method audit missing; expected object; valid forecast retained")
    value = result["method_audit"]
    if isinstance(value, dict):
        return out("object", True, value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return out("missing", False, None, "Candidate method audit missing (blank string); expected object; valid forecast retained")
        candidate = text
        if candidate.startswith("```"):
            candidate = candidate.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        parsed, parsed_ok = None, False
        try:
            parsed = json.loads(candidate, object_pairs_hook=unique_object)
            parsed_ok = True
        except ValueError:
            parsed_ok = False
        if parsed_ok and isinstance(parsed, dict):
            return out("json_string_object", True, parsed,
                       "wrong type: str (JSON-encoded object), expected object; decoded copy kept in method_audit_normalized; valid forecast retained")
        raw = value if len(value) <= AUDIT_MAX_RAW_CHARS else value[:AUDIT_MAX_RAW_CHARS]
        if parsed_ok:
            return out("wrong_type", False, {"raw_text": raw, "format": "string"},
                       "wrong type: str (JSON-encoded " + type(parsed).__name__ + "), expected object; valid forecast retained")
        return out("wrong_type", False, {"raw_text": raw, "format": "string"},
                   "wrong type: str, expected object; valid forecast retained")
    return out("wrong_type", False, {"raw_value": value if isinstance(value, (int, float, bool, list)) else str(value)[:AUDIT_MAX_RAW_CHARS], "format": type(value).__name__},
               "wrong type: " + type(value).__name__ + ", expected object; valid forecast retained")
