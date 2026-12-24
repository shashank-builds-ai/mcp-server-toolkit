"""Combinator and constraint coverage for the JSON Schema subset."""

import math
import unittest

from mcp_toolkit.validation import validate


class CombinatorTests(unittest.TestCase):
    def test_all_of_passes_when_every_branch_passes(self):
        schema = {"allOf": [{"type": "integer"}, {"minimum": 2}, {"maximum": 5}]}
        self.assertEqual(validate(schema, 3), [])

    def test_all_of_reports_the_failing_branch(self):
        schema = {"allOf": [{"type": "integer"}, {"minimum": 2}]}
        errors = validate(schema, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn(">= 2", errors[0])

    def test_any_of_passes_when_one_branch_matches(self):
        schema = {"anyOf": [{"type": "string"}, {"type": "integer", "minimum": 10}]}
        self.assertEqual(validate(schema, "x"), [])
        self.assertEqual(validate(schema, 10), [])

    def test_any_of_fails_when_no_branch_matches(self):
        schema = {"anyOf": [{"type": "string"}, {"type": "integer", "minimum": 10}]}
        self.assertTrue(validate(schema, 3))

    def test_one_of_passes_with_exactly_one_match(self):
        schema = {"oneOf": [{"type": "integer"}, {"type": "string"}]}
        self.assertEqual(validate(schema, 3), [])

    def test_one_of_fails_with_zero_matches(self):
        schema = {"oneOf": [{"type": "integer"}, {"type": "string"}]}
        errors = validate(schema, 3.5)
        self.assertTrue(any("matched 0" in e for e in errors))

    def test_one_of_fails_with_two_matches(self):
        schema = {"oneOf": [{"type": "number"}, {"minimum": 0}]}
        errors = validate(schema, 3)
        self.assertTrue(any("matched 2" in e for e in errors))

    def test_not_rejects_a_matching_value(self):
        self.assertTrue(validate({"not": {"type": "string"}}, "x"))

    def test_not_allows_a_non_matching_value(self):
        self.assertEqual(validate({"not": {"type": "string"}}, 3), [])

    def test_combinator_nested_inside_a_property(self):
        schema = {"type": "object", "properties": {
            "id": {"anyOf": [{"type": "string", "minLength": 3},
                             {"type": "integer", "minimum": 1}]}}}
        self.assertEqual(validate(schema, {"id": "abc"}), [])
        self.assertEqual(validate(schema, {"id": 7}), [])
        errors = validate(schema, {"id": "ab"})
        self.assertTrue(any(e.startswith("$.id") for e in errors))


class ConstraintTests(unittest.TestCase):
    def test_multiple_of_integer(self):
        self.assertEqual(validate({"multipleOf": 3}, 9), [])
        self.assertTrue(validate({"multipleOf": 3}, 10))

    def test_multiple_of_float_with_rounding_tolerance(self):
        self.assertEqual(validate({"multipleOf": 0.1}, 0.3), [])
        self.assertTrue(validate({"multipleOf": 0.1}, 0.35))

    def test_multiple_of_invalid_divisor_fails_closed(self):
        self.assertTrue(validate({"multipleOf": 0}, 9))
        self.assertTrue(validate({"multipleOf": -2}, 9))
        self.assertTrue(validate({"multipleOf": True}, 9))

    def test_unique_items_rejects_duplicates(self):
        self.assertTrue(validate({"uniqueItems": True}, [1, 2, 1]))

    def test_unique_items_treats_bool_and_int_as_distinct(self):
        self.assertEqual(validate({"uniqueItems": True}, [1, True, "1"]), [])

    def test_unique_items_uses_json_equality_for_containers(self):
        self.assertTrue(validate({"uniqueItems": True}, [{"a": 1}, {"a": 1.0}]))
        self.assertEqual(validate({"uniqueItems": True}, [{"a": 1}, {"a": 2}]), [])

    def test_min_properties(self):
        self.assertTrue(validate({"minProperties": 2}, {"a": 1}))
        self.assertEqual(validate({"minProperties": 2}, {"a": 1, "b": 2}), [])

    def test_max_properties(self):
        self.assertTrue(validate({"maxProperties": 1}, {"a": 1, "b": 2}))
        self.assertEqual(validate({"maxProperties": 1}, {"a": 1}), [])

    def test_dependent_required_missing_dependent(self):
        schema = {"dependentRequired": {"credit_card": ["billing_address"]}}
        errors = validate(schema, {"credit_card": "4111"})
        self.assertTrue(any("billing_address" in e for e in errors))

    def test_dependent_required_satisfied_or_trigger_absent(self):
        schema = {"dependentRequired": {"credit_card": ["billing_address"]}}
        self.assertEqual(
            validate(schema, {"credit_card": "4111", "billing_address": "x"}), [])
        self.assertEqual(validate(schema, {"name": "Ada"}), [])

    def test_property_names_pattern_rejects_bad_key(self):
        schema = {"propertyNames": {"pattern": "^[a-z_]+$"}}
        errors = validate(schema, {"good_key": 1, "Bad-Key": 2})
        self.assertEqual(len(errors), 1)
        self.assertIn("Bad-Key", errors[0])

    def test_property_names_accepts_matching_keys(self):
        schema = {"propertyNames": {"pattern": "^[a-z_]+$", "maxLength": 10}}
        self.assertEqual(validate(schema, {"good_key": 1, "other": 2}), [])


class StrictEqualityAndFiniteTests(unittest.TestCase):
    def test_const_bool_does_not_equal_int(self):
        self.assertTrue(validate({"const": 1}, True))
        self.assertEqual(validate({"const": True}, True), [])

    def test_enum_bool_does_not_equal_int_but_float_equals_int(self):
        self.assertTrue(validate({"enum": [1, 2]}, True))
        self.assertEqual(validate({"enum": [1, 2]}, 1.0), [])

    def test_nan_is_rejected_even_with_bounds(self):
        # NaN comparisons are all False, so bounds alone would pass it.
        self.assertTrue(validate({"type": "number", "minimum": 0}, math.nan))

    def test_infinity_is_rejected(self):
        self.assertTrue(validate({"type": "number"}, math.inf))
        self.assertTrue(validate({"type": "number"}, -math.inf))


if __name__ == "__main__":
    unittest.main()
