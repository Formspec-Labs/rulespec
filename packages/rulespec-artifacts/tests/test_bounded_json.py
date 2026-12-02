"""Tests for bounded JSON nesting, integer-digit guards, and format 1.0 compatibility."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rulespec_artifacts import (
    MAX_DEPTH,
    MAX_INTEGER_DIGITS,
    ROOT_OBJECT_KEY,
    ArtifactPin,
    ArtifactVerificationError,
    JsonBoundError,
    LocalMemberSource,
    Producer,
    admit_artifact,
    build_artifact_root,
    canonical_json_bytes,
    parse_admitted_json,
    parse_canonical_json,
    sha256_digest,
    stamp_root,
    verify_artifact,
)
from rulespec_artifacts._artifact import _CanonicalArrayStream
from rulespec_artifacts._bounded_json import loads


class BoundedJsonTests(unittest.TestCase):
    def test_constants_match_contract(self) -> None:
        self.assertEqual(MAX_DEPTH, 128)
        self.assertEqual(MAX_INTEGER_DIGITS, 4300)
        self.assertTrue(issubclass(JsonBoundError, ValueError))
        self.assertTrue(issubclass(ArtifactVerificationError, ValueError))

    def test_depth_bounded_at_exact_limit_for_arrays_and_objects(self) -> None:
        for opening, closing in (("[", "]"), ('{"k":', "}")):
            with self.subTest(opening=opening):
                at_bound = (opening * MAX_DEPTH + "0" + closing * MAX_DEPTH).encode(
                    "utf-8"
                )
                expected = loads(at_bound.decode("utf-8"))
                self.assertEqual(
                    parse_canonical_json(at_bound, max_depth=MAX_DEPTH), expected
                )
                self.assertEqual(
                    parse_admitted_json(at_bound, max_depth=MAX_DEPTH), expected
                )

                past_bound_str = (
                    opening * (MAX_DEPTH + 1) + "0" + closing * (MAX_DEPTH + 1)
                )
                past_bound = past_bound_str.encode("utf-8")
                expected_msg = (
                    f"JSON nesting exceeds {MAX_DEPTH} levels at char "
                    f"{len(opening) * MAX_DEPTH}"
                )
                with self.assertRaises(JsonBoundError) as bound_err:
                    loads(past_bound_str)
                self.assertEqual(str(bound_err.exception), expected_msg)

                for parser in (parse_canonical_json, parse_admitted_json):
                    with self.assertRaises(ArtifactVerificationError) as err:
                        parser(past_bound, max_depth=MAX_DEPTH)
                    self.assertIsInstance(err.exception, ValueError)
                    self.assertEqual(err.exception.issue.code, "invalid.root-syntax")
                    self.assertEqual(err.exception.issue.path, "$")
                    self.assertEqual(err.exception.issue.message, expected_msg)

                # Default format-1.0 readers preserve depth-129 compatibility.
                self.assertEqual(
                    parse_canonical_json(past_bound),
                    parse_admitted_json(past_bound),
                )

    def test_depth_counts_arrays_and_objects_together(self) -> None:
        at_bound = ('[{"a":' * 63 + "[0]" + "}]" * 63).encode("utf-8")
        self.assertIsNotNone(parse_canonical_json(at_bound, max_depth=MAX_DEPTH))
        self.assertIsNotNone(parse_admitted_json(at_bound, max_depth=MAX_DEPTH))

        past_bound = ('[{"a":' * 64 + "[0]" + "}]" * 64).encode("utf-8")
        for parser in (parse_canonical_json, parse_admitted_json):
            with self.assertRaises(ArtifactVerificationError) as err:
                parser(past_bound, max_depth=MAX_DEPTH)
            self.assertIn(
                "JSON nesting exceeds 128 levels at char 384", str(err.exception)
            )

    def test_brackets_inside_strings_do_not_count_as_nesting(self) -> None:
        samples = [
            b'"' + b"[" * 1000 + b'"',
            b'"\\"' + b"[" * 1000 + b'"',
            b'["\\\\","' + b"{" * 1000 + b'"]',
            b'{"' + b"[" * 500 + b'":"' + b"{" * 500 + b'"}',
        ]
        for raw in samples:
            with self.subTest(prefix=raw[:20]):
                canonical = parse_canonical_json(raw, max_depth=MAX_DEPTH)
                admitted = parse_admitted_json(raw, max_depth=MAX_DEPTH)
                self.assertEqual(canonical, admitted)

    def test_very_deep_inputs_raise_value_error_not_recursion_error(self) -> None:
        for depth in (MAX_DEPTH + 1, 900, 5_000, 200_000):
            raw = b"[" * depth + b"]" * depth
            with self.subTest(depth=depth):
                with self.assertRaises(JsonBoundError):
                    loads(raw.decode("utf-8"))
                for parser in (parse_canonical_json, parse_admitted_json):
                    with self.assertRaises(ArtifactVerificationError) as err:
                        parser(raw, max_depth=MAX_DEPTH)
                    self.assertIsInstance(err.exception, ValueError)
                    self.assertEqual(err.exception.issue.code, "invalid.root-syntax")

        # Even without opt-in max_depth, decoder RecursionError translates cleanly
        # to ArtifactVerificationError on every CPython build regardless of stack budget.
        with mock.patch(
            "rulespec_artifacts._bounded_json.json.loads",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            for parser in (parse_canonical_json, parse_admitted_json):
                with self.assertRaises(ArtifactVerificationError) as err:
                    parser(b"[1]")
                self.assertEqual(err.exception.issue.code, "invalid.root-syntax")
                self.assertIn("recursion limit", err.exception.issue.message)

    def test_near_recursion_limit_never_leaks_recursion_error(self) -> None:
        deep = b"[" * 10_000 + b"]" * 10_000
        shallow = b"[" * MAX_DEPTH + b"]" * MAX_DEPTH

        def descend(remaining: int) -> None:
            if remaining > 0:
                descend(remaining - 1)
                return
            for parser in (parse_canonical_json, parse_admitted_json):
                with self.assertRaises(ArtifactVerificationError):
                    parser(deep, max_depth=MAX_DEPTH)
                try:
                    parser(shallow, max_depth=MAX_DEPTH)
                except ArtifactVerificationError as err:
                    self.assertIn("recursion limit", err.issue.message)

        limit = sys.getrecursionlimit()
        descend(max(limit - 120, 1))

    def test_circular_python_container_is_refused_cleanly(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        with self.assertRaises(ArtifactVerificationError) as err:
            canonical_json_bytes(cycle)
        self.assertEqual(err.exception.issue.code, "invalid.root-syntax")
        self.assertIn("circular", err.exception.issue.message)

    def test_integer_digit_bound_independent_of_interpreter_setting(self) -> None:
        at_limit_pos = ("9" * MAX_INTEGER_DIGITS).encode("ascii")
        at_limit_neg = ("-" + "9" * MAX_INTEGER_DIGITS).encode("ascii")
        over_limit_pos = ("9" * (MAX_INTEGER_DIGITS + 1)).encode("ascii")
        over_limit_neg = ("-" + "9" * (MAX_INTEGER_DIGITS + 1)).encode("ascii")

        self.assertEqual(parse_admitted_json(at_limit_pos), int(at_limit_pos))
        self.assertEqual(parse_admitted_json(at_limit_neg), int(at_limit_neg))

        previous = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(0)
        try:
            for literal in (over_limit_pos, over_limit_neg):
                with self.subTest(signed=literal.startswith(b"-")):
                    wrapped = b"[" + literal + b"]"
                    with self.assertRaises(JsonBoundError) as bound_err:
                        loads(wrapped.decode("ascii"))
                    self.assertIn(
                        f"{MAX_INTEGER_DIGITS + 1} digits", str(bound_err.exception)
                    )
                    for parser in (parse_canonical_json, parse_admitted_json):
                        with self.assertRaises(ArtifactVerificationError) as err:
                            parser(wrapped, path="$/rows/0", code="invalid.schema")
                        self.assertIsInstance(err.exception, ValueError)
                        self.assertEqual(err.exception.issue.code, "invalid.schema")
                        self.assertEqual(err.exception.issue.path, "$/rows/0")
                        self.assertIn(
                            f"{MAX_INTEGER_DIGITS + 1} digits",
                            err.exception.issue.message,
                        )
        finally:
            sys.set_int_max_str_digits(previous)

    def test_lowered_interpreter_int_limit_converts_to_bound_error(self) -> None:
        literal = b"9" * 700
        previous = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(640)
        try:
            with self.assertRaises(JsonBoundError) as bound_err:
                loads(literal.decode("ascii"))
            self.assertIn(
                "more than this interpreter converts", str(bound_err.exception)
            )
            for parser in (parse_canonical_json, parse_admitted_json):
                with self.assertRaises(ArtifactVerificationError) as err:
                    parser(literal)
                self.assertIn(
                    "more than this interpreter converts", err.exception.issue.message
                )
        finally:
            sys.set_int_max_str_digits(previous)

    def test_verify_artifact_refuses_deeply_nested_root_without_recursion_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / ROOT_OBJECT_KEY).write_bytes(b"[" * 5_000 + b"]" * 5_000)
            bounded = verify_artifact(LocalMemberSource(root), max_depth=MAX_DEPTH)
            self.assertIsNone(bounded.artifact)
            self.assertEqual(bounded.code, "invalid.root-syntax")
            self.assertIn("JSON nesting exceeds 128 levels", bounded.issues[0].message)

            # Shallow non-object root fails shape validation under default 1.0 verify.
            (root / ROOT_OBJECT_KEY).write_bytes(b"[1]")
            default_res = verify_artifact(LocalMemberSource(root))
            self.assertIsNone(default_res.artifact)
            self.assertEqual(default_res.code, "invalid.schema")

            # Simulated decoder RecursionError translates cleanly to invalid.root-syntax
            # without depending on platform-specific CPython recursion budgets.
            with mock.patch(
                "rulespec_artifacts._bounded_json.json.loads",
                side_effect=RecursionError("maximum recursion depth exceeded"),
            ):
                rec_res = verify_artifact(LocalMemberSource(root))
            self.assertIsNone(rec_res.artifact)
            self.assertEqual(rec_res.code, "invalid.root-syntax")
            self.assertIn("recursion limit", rec_res.issues[0].message)

    def test_manifest_stream_refuses_deep_and_oversized_integer_entries(self) -> None:
        deep_manifest = b"[" + b"[" * (MAX_DEPTH + 5) + b"]" * (MAX_DEPTH + 5) + b"]"
        stream = _CanonicalArrayStream(
            io.BytesIO(deep_manifest),
            path="manifests/all.json",
            byte_limit=1024 * 1024,
            byte_limit_code="invalid.limit",
            chunk_bytes=64,
        )
        with self.assertRaises(ArtifactVerificationError) as err:
            list(stream)
        self.assertEqual(err.exception.issue.code, "invalid.manifest")
        self.assertIn("JSON nesting exceeds 128 levels", err.exception.issue.message)

        big_int_manifest = b'[{"a":' + b"9" * (MAX_INTEGER_DIGITS + 1) + b"}]"
        int_stream = _CanonicalArrayStream(
            io.BytesIO(big_int_manifest),
            path="manifests/all.json",
            byte_limit=1024 * 1024,
            byte_limit_code="invalid.limit",
            chunk_bytes=64,
        )
        with self.assertRaises(ArtifactVerificationError) as int_err:
            list(int_stream)
        self.assertEqual(int_err.exception.issue.code, "invalid.manifest")
        self.assertIn(f"{MAX_INTEGER_DIGITS + 1} digits", int_err.exception.issue.message)

    def test_canonical_encoder_and_reader_share_exact_opt_in_depth_boundary(self) -> None:
        nested_ok: object = 0
        for _ in range(MAX_DEPTH):
            nested_ok = [nested_ok]
        encoded = canonical_json_bytes(nested_ok, max_depth=MAX_DEPTH)
        self.assertEqual(parse_canonical_json(encoded, max_depth=MAX_DEPTH), nested_ok)

        nested_deep = [nested_ok]  # MAX_DEPTH + 1 containers
        with self.assertRaises(ArtifactVerificationError) as enc_err:
            canonical_json_bytes(nested_deep, max_depth=MAX_DEPTH)
        self.assertEqual(enc_err.exception.issue.code, "invalid.root-syntax")
        self.assertIn(
            f"JSON nesting exceeds {MAX_DEPTH} levels", enc_err.exception.issue.message
        )

        raw_deep = b"[" + encoded + b"]"
        with self.assertRaises(ArtifactVerificationError) as dec_err:
            parse_canonical_json(raw_deep, max_depth=MAX_DEPTH)
        self.assertEqual(dec_err.exception.issue.code, "invalid.root-syntax")

        # Default format-1.0 encoder and reader still round-trip depth-129 cleanly.
        self.assertEqual(canonical_json_bytes(nested_deep), raw_deep)
        self.assertEqual(parse_canonical_json(raw_deep), nested_deep)

    def test_format_1_0_base_stamped_depth_129_root_remains_admitted(self) -> None:
        # Authentic pinned bytes/digests stamped under base format 1.0 (commit 65216fc4ec)
        # for root(1) -> spec(2) -> 127 nested arrays = 129 total JSON containers.
        producer = Producer(
            "test-product",
            "git:https://example.test/product@" + "1" * 40,
            "urn:test:verifier",
            "1",
            "pkg:pypi/rulespec-artifacts@1.1.3?checksum=sha256:" + "2" * 64,
        )
        deep_payload: object = 1
        for _ in range(MAX_DEPTH - 1):  # 127 arrays -> total root depth 129
            deep_payload = [deep_payload]

        root_doc = stamp_root(
            build_artifact_root(
                kind="unknown-test-kind",
                spec={"payload": deep_payload},
                producer=producer,
            )
        )
        raw = canonical_json_bytes(root_doc)
        self.assertEqual(
            root_doc["logicalId"],
            "urn:spicy:artifact:unknown-test-kind:c8babd80ba54e88e7f840a8d8c798c2d20096d3887b5b8f78527dbaea6c56ab9",
        )
        self.assertEqual(
            root_doc["artifactDigest"],
            "sha256:326565c4390801d66dd0047d53f92de63291d3fbbeea5b25106aff0deebaec2c",
        )
        self.assertEqual(len(raw), 1013)
        self.assertEqual(
            sha256_digest(raw),
            "sha256:68d8349f33f285b9392642c6d5b89961bac44e6b7502b9a6b80defb575c4d90a",
        )

        pin = ArtifactPin(
            logical_id=root_doc["logicalId"],
            artifact_digest=root_doc["artifactDigest"],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root_dir = Path(tmpdir)
            (root_dir / ROOT_OBJECT_KEY).write_bytes(raw)

            # Format 1.0 default verify_artifact and admit_artifact MUST remain compatible.
            verified = verify_artifact(LocalMemberSource(root_dir), expected_pin=pin)
            self.assertIsNotNone(verified.artifact)
            self.assertEqual(verified.artifact.root, root_doc)
            admitted = admit_artifact(LocalMemberSource(root_dir), expected_pin=pin)
            self.assertEqual(admitted.root, root_doc)

            # Opt-in max_depth=MAX_DEPTH enforces the 128-level ceiling symmetrically.
            bounded = verify_artifact(
                LocalMemberSource(root_dir),
                expected_pin=pin,
                max_depth=MAX_DEPTH,
            )
            self.assertIsNone(bounded.artifact)
            self.assertEqual(bounded.code, "invalid.root-syntax")
            self.assertIn(f"JSON nesting exceeds {MAX_DEPTH} levels", bounded.issues[0].message)

        # Depth-128 root passes BOTH default 1.0 admission and opt-in max_depth=MAX_DEPTH.
        at_limit_payload: object = 1
        for _ in range(MAX_DEPTH - 2):  # 126 arrays -> total root depth 128
            at_limit_payload = [at_limit_payload]
        at_limit_root = build_artifact_root(
            kind="unknown-test-kind",
            spec={"payload": at_limit_payload},
            producer=producer,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root_dir = Path(tmpdir)
            (root_dir / ROOT_OBJECT_KEY).write_bytes(
                canonical_json_bytes(at_limit_root, max_depth=MAX_DEPTH)
            )
            ok = verify_artifact(LocalMemberSource(root_dir), max_depth=MAX_DEPTH)
            self.assertIsNotNone(ok.artifact)
            self.assertEqual(ok.artifact.root, at_limit_root)

    def test_manifest_stream_matches_whole_document_depth_boundary(self) -> None:
        prefix = b'{"format":"spicy-artifact-members","members":'
        suffix = b"}"
        # Enclosing document object (1) + members array (2) leaves MAX_DEPTH - 2 containers for entry.
        entry_ok_bytes = b"[" * (MAX_DEPTH - 2) + b"]" * (MAX_DEPTH - 2)
        doc_ok = prefix + b"[" + entry_ok_bytes + b"]" + suffix
        whole_ok = parse_canonical_json(doc_ok, max_depth=MAX_DEPTH)
        stream_ok = _CanonicalArrayStream(
            io.BytesIO(doc_ok),
            path="manifests/all.json",
            byte_limit=1024 * 1024,
            byte_limit_code="invalid.limit",
            prefix=prefix,
            suffix=suffix,
            chunk_bytes=64,
        )
        self.assertEqual(list(stream_ok), whole_ok["members"])

        # One additional container pushes whole document (with max_depth) AND stream past MAX_DEPTH.
        entry_deep_bytes = b"[" * (MAX_DEPTH - 1) + b"]" * (MAX_DEPTH - 1)
        doc_deep = prefix + b"[" + entry_deep_bytes + b"]" + suffix
        with self.assertRaises(ArtifactVerificationError):
            parse_canonical_json(doc_deep, max_depth=MAX_DEPTH)
        stream_deep = _CanonicalArrayStream(
            io.BytesIO(doc_deep),
            path="manifests/all.json",
            byte_limit=1024 * 1024,
            byte_limit_code="invalid.limit",
            prefix=prefix,
            suffix=suffix,
            chunk_bytes=64,
        )
        with self.assertRaises(ArtifactVerificationError) as stream_err:
            list(stream_deep)
        self.assertEqual(stream_err.exception.issue.code, "invalid.manifest")
        self.assertIn(
            f"JSON nesting exceeds {MAX_DEPTH} levels", stream_err.exception.issue.message
        )


if __name__ == "__main__":
    unittest.main()
