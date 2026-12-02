from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import canonical_corpus_runner

from rulespec_artifacts import (
    ROOT_OBJECT_KEY,
    ArtifactInput,
    ArtifactVerificationError,
    FramedSection,
    ImmutableBlobReceipt,
    ImmutableMemberReceipt,
    KnownLimit,
    LocalBlobSource,
    LocalMemberSource,
    MemberManifestReference,
    MemberNotFoundError,
    MemberSourceError,
    PinnedLocalDirectory,
    Producer,
    ReceiptBlobSource,
    ReceiptMemberSource,
    _artifact,
    admit_artifact,
    build_artifact_root,
    canonical_json_bytes,
    describe_member,
    describe_member_from_receipt,
    framed_section_digest,
    iter_member_descriptors,
    move_child_directory_no_replace,
    parse_canonical_json,
    publish_child_directory_no_replace,
    publish_directory_no_replace,
    resources,
    schema_bundle_digest,
    sha256_digest,
    verify_artifact,
)
from rulespec_artifacts import __version__ as PACKAGE_VERSION


class MemorySource:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def keys(self) -> tuple[str, ...]:
        return tuple(self.files)

    @contextlib.contextmanager
    def open(self, key: str):  # type: ignore[no-untyped-def]
        if key not in self.files:
            raise MemberNotFoundError(key)
        yield io.BytesIO(self.files[key])


class ReceiptMemorySource(MemorySource):
    """Test one object store without reading admitted payload bytes."""

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        receipt_overrides: dict[str, object] | None = None,
    ) -> None:
        super().__init__(files)
        self.opened: list[str] = []
        self.receipt_overrides = receipt_overrides or {}

    @contextlib.contextmanager
    def open(self, key: str):  # type: ignore[no-untyped-def]
        self.opened.append(key)
        with super().open(key) as stream:
            yield stream

    def receipt(self, object_key: str) -> ImmutableMemberReceipt | None:
        if object_key in self.receipt_overrides:
            return self.receipt_overrides[object_key]  # type: ignore[return-value]
        if object_key not in self.files:
            raise MemberNotFoundError(object_key)
        payload = self.files[object_key]
        return ImmutableMemberReceipt(
            object_key=object_key,
            byte_size=len(payload),
            sha256=sha256_digest(payload),
            version_id=f"version:{object_key}",
        )


class ReceiptMemoryBlobSource:
    """Test an external blob store using immutable receipts without body reads."""

    def __init__(
        self,
        blobs: dict[str, bytes],
        *,
        receipt_overrides: dict[str, object] | None = None,
        use_etag: bool = True,
    ) -> None:
        self.blobs = blobs
        self.opened: list[str] = []
        self.receipt_overrides = receipt_overrides or {}
        self.use_etag = use_etag

    @contextlib.contextmanager
    def open(self, blob_ref: str):  # type: ignore[no-untyped-def]
        self.opened.append(blob_ref)
        if blob_ref not in self.blobs:
            raise MemberNotFoundError(blob_ref)
        yield io.BytesIO(self.blobs[blob_ref])

    def receipt(self, blob_ref: str) -> ImmutableBlobReceipt | None:
        if blob_ref in self.receipt_overrides:
            return self.receipt_overrides[blob_ref]  # type: ignore[return-value]
        if blob_ref not in self.blobs:
            raise MemberNotFoundError(blob_ref)
        payload = self.blobs[blob_ref]
        if self.use_etag:
            return ImmutableBlobReceipt(
                blob_ref=blob_ref,
                byte_size=len(payload),
                etag=f'"etag-{blob_ref[-12:]}-1"',
            )
        return ImmutableBlobReceipt(
            blob_ref=blob_ref,
            byte_size=len(payload),
            version_id=f"version:{blob_ref}",
        )


def producer(implementation: str = "1") -> Producer:
    return Producer(
        product="test-product",
        implementation_id=f"git:https://example.test/product@{implementation * 40}",
        verifier_id="urn:test:verifier",
        verifier_version="1.0.0",
        verifier_implementation_id=(
            f"pkg:pypi/rulespec-artifacts@{PACKAGE_VERSION}?checksum=sha256:"
            + "2" * 64
        ),
    )


def artifact_files(
    *, external: bool = False
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    payload = b'{"id":"a"}\n'
    files: dict[str, bytes] = {}
    blobs: dict[str, bytes] = {}
    if external:
        digest = sha256_digest(payload)
        descriptor = describe_member_from_receipt(
            blob_ref=digest,
            role="records",
            media_type="application/jsonl",
            byte_size=len(payload),
            record_count=1,
        )
        blobs[digest] = payload
    else:
        files["records/a.jsonl"] = payload
        descriptor = describe_member(
            MemorySource(files),
            object_key="records/a.jsonl",
            role="records",
            media_type="application/jsonl",
            record_count=1,
        )
    reference, raw_manifest = MemberManifestReference.for_members(
        scope_kind="global",
        scope_id="all",
        object_key="manifests/all.json",
        members=(descriptor,),
    )
    files[reference.object_key] = raw_manifest
    root = build_artifact_root(
        kind="test-artifact",
        spec={"profile": "1"},
        producer=producer(),
        manifests=(reference,),
    )
    files[ROOT_OBJECT_KEY] = canonical_json_bytes(root)
    return files, blobs


class CanonicalTests(unittest.TestCase):
    def test_shared_golden_corpus_covers_encoder_and_parser_boundaries(self) -> None:
        observations = canonical_corpus_runner.evaluate_corpus(
            resources.canonical_json_corpus()
        )
        self.assertEqual(len(observations["encodeAccepted"]), 16)
        self.assertEqual(len(observations["encodeRejected"]), 13)
        self.assertEqual(len(observations["parseRejected"]), 15)

    def test_canonical_json_uses_utf16_order_and_refuses_floats(self) -> None:
        self.assertEqual(
            canonical_json_bytes({"\ue000": 1, "\U00010000": 2}),
            b'{"\xf0\x90\x80\x80":2,"\xee\x80\x80":1}',
        )
        with self.assertRaises(ArtifactVerificationError):
            canonical_json_bytes({"not-exact": 0.5})
        with self.assertRaises(ArtifactVerificationError):
            parse_canonical_json(b'{"b":2,"a":1}')

    def test_framed_section_digest_streams_and_checks_counts(self) -> None:
        records = ({"id": value} for value in ("a", "b"))
        first = framed_section_digest(
            "urn:test:records/1",
            (FramedSection("records", 2, records),),
        )
        second = framed_section_digest(
            "urn:test:records/1",
            (FramedSection("records", 2, ({"id": "a"}, {"id": "b"})),),
        )
        self.assertEqual(first, second)
        with self.assertRaisesRegex(ValueError, "declared 2 records"):
            framed_section_digest(
                "urn:test:records/1",
                (FramedSection("records", 2, ({"id": "a"},)),),
            )

    def test_schema_bundle_ignores_only_ids_and_closes_relative_refs(self) -> None:
        base = {
            "root.json": {
                "$id": "https://one.example/root",
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$ref": "parts/item.json#/$defs/item",
            },
            "parts/item.json": {
                "$id": "https://one.example/item",
                "$defs": {"item": {"type": "string"}},
            },
        }
        changed_ids = json.loads(json.dumps(base))
        changed_ids["root.json"]["$id"] = "https://two.example/root"
        changed_ids["parts/item.json"]["$id"] = "https://two.example/item"
        self.assertEqual(schema_bundle_digest(base), schema_bundle_digest(changed_ids))
        with self.assertRaisesRegex(ValueError, "missing schema"):
            schema_bundle_digest({"root.json": {"$ref": "missing.json"}})


# RS-2: `_string_bytes` and `_utf16_sort_key` are the innermost hot-path
# functions of canonical_json_bytes, called once per string/key across every
# record of a build. These tests hold their optimized shape (an optional
# msgspec accelerator, an lru_cache keyed only on the string) to the same
# byte-identical, fail-closed behavior the unoptimized json.dumps call had.
_HARD_CHARACTER_SET = (
    [""]
    + [chr(codepoint) for codepoint in range(0x20)]  # every C0 control
    + [chr(0x7F)]  # DEL
    + ['"', "\\", "a\"b\\c\td\ne\rf"]
    + ["\U0001F600", "\U0001F4A9\U0001F680"]  # non-BMP emoji
    + ["é", "ņ̃"]  # combining acute, combining tilde+cedilla
    + ["مرحبا العالم"]  # Arabic RTL
    + ["שלום"]  # Hebrew RTL
    + [" ", " ", "line1 line2 line3"]
    + ["x" * 200_000]  # very long plain string
    + [("é\n\t\"\\" * 5_000)]  # very long string mixing multibyte + escapes
)


class StringEncodingTests(unittest.TestCase):
    """Cover RS-2: the msgspec/json switch and the lru_cache on _string_bytes
    and _utf16_sort_key stay byte-identical to, and fail exactly like, the
    original uncached json.dumps-only implementation.
    """

    def setUp(self) -> None:
        self._original_msgspec = _artifact.msgspec
        _artifact._encode_string_cached.cache_clear()
        _artifact._sort_key_bytes_cached.cache_clear()

    def tearDown(self) -> None:
        _artifact.msgspec = self._original_msgspec
        _artifact._encode_string_cached.cache_clear()
        _artifact._sort_key_bytes_cached.cache_clear()

    def _string_bytes_forcing_msgspec(self, value: str, *, active: bool) -> bytes:
        _artifact.msgspec = self._original_msgspec if active else None
        _artifact._encode_string_cached.cache_clear()
        return _artifact._string_bytes(value, path="$")

    @unittest.skipUnless(_artifact.msgspec is not None, "msgspec is not installed")
    def test_msgspec_and_json_paths_are_byte_identical(self) -> None:
        for value in _HARD_CHARACTER_SET:
            with self.subTest(value=repr(value)[:60]):
                via_msgspec = self._string_bytes_forcing_msgspec(value, active=True)
                via_json = self._string_bytes_forcing_msgspec(value, active=False)
                self.assertEqual(via_msgspec, via_json)
                # And both agree with a from-scratch json.dumps call, so the
                # accelerator is measured against the ground truth, not just
                # against itself.
                self.assertEqual(
                    via_json,
                    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                )

    def test_json_fallback_matches_json_dumps_when_msgspec_is_unavailable(self) -> None:
        # Runs regardless of whether msgspec happens to be installed: forcing
        # the module flag off is what proves the package "works unchanged
        # where msgspec is absent," not just that the two happen to agree.
        for value in _HARD_CHARACTER_SET:
            with self.subTest(value=repr(value)[:60]):
                encoded = self._string_bytes_forcing_msgspec(value, active=False)
                self.assertEqual(
                    encoded,
                    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                )

    def test_lone_surrogate_refuses_via_json_fallback(self) -> None:
        for surrogate in ("\ud800", "\udc00"):
            with self.subTest(surrogate=repr(surrogate)):
                _artifact.msgspec = None
                _artifact._encode_string_cached.cache_clear()
                with self.assertRaises(ArtifactVerificationError) as ctx:
                    _artifact._string_bytes(surrogate, path="$/example")
                self.assertEqual(ctx.exception.issue.code, "invalid.root-syntax")
                self.assertEqual(ctx.exception.issue.path, "$/example")
                self.assertIn("lone Unicode surrogate", ctx.exception.issue.message)

    @unittest.skipUnless(_artifact.msgspec is not None, "msgspec is not installed")
    def test_lone_surrogate_refuses_via_msgspec(self) -> None:
        for surrogate in ("\ud800", "\udc00"):
            with self.subTest(surrogate=repr(surrogate)):
                _artifact.msgspec = self._original_msgspec
                _artifact._encode_string_cached.cache_clear()
                with self.assertRaises(ArtifactVerificationError) as ctx:
                    _artifact._string_bytes(surrogate, path="$/example")
                self.assertEqual(ctx.exception.issue.code, "invalid.root-syntax")
                self.assertEqual(ctx.exception.issue.path, "$/example")
                self.assertIn("lone Unicode surrogate", ctx.exception.issue.message)
                # msgspec really did run: it raises UnicodeEncodeError just as
                # json.dumps does (unlike orjson, which raises TypeError and
                # would slip past this handler), so both backends land on the
                # same diagnostic code and path.
                with self.assertRaises(UnicodeEncodeError):
                    _artifact.msgspec.json.encode(surrogate)

    def test_utf16_sort_key_lone_surrogate_refuses(self) -> None:
        for surrogate in ("\ud800", "\udc00"):
            with self.subTest(surrogate=repr(surrogate)):
                _artifact._sort_key_bytes_cached.cache_clear()
                with self.assertRaises(ArtifactVerificationError) as ctx:
                    _artifact._utf16_sort_key(surrogate)
                self.assertEqual(ctx.exception.issue.code, "invalid.root-syntax")
                self.assertEqual(ctx.exception.issue.path, "$")
                self.assertIn("lone Unicode surrogate", ctx.exception.issue.message)

    def test_repeated_string_hits_the_cache_and_path_is_not_a_cache_key(self) -> None:
        _artifact._encode_string_cached.cache_clear()
        value = "document_number"
        self.assertEqual(_artifact._encode_string_cached.cache_info().hits, 0)

        first = _artifact._string_bytes(value, path="$/records/0/key")
        after_first = _artifact._encode_string_cached.cache_info()
        self.assertEqual(after_first.misses, 1)
        self.assertEqual(after_first.hits, 0)

        # A different path for the same string must still hit the cache --
        # path is excluded from the cache key on purpose, or every call in a
        # real build (where the path differs per record) would miss.
        second = _artifact._string_bytes(value, path="$/records/1/key")
        after_second = _artifact._encode_string_cached.cache_info()
        self.assertEqual(after_second.misses, 1)
        self.assertEqual(after_second.hits, 1)
        self.assertEqual(first, second)

    def test_repeated_sort_key_hits_the_cache(self) -> None:
        _artifact._sort_key_bytes_cached.cache_clear()
        value = "document_number"
        _artifact._utf16_sort_key(value)
        after_first = _artifact._sort_key_bytes_cached.cache_info()
        self.assertEqual(after_first.misses, 1)
        self.assertEqual(after_first.hits, 0)
        _artifact._utf16_sort_key(value)
        after_second = _artifact._sort_key_bytes_cached.cache_info()
        self.assertEqual(after_second.misses, 1)
        self.assertEqual(after_second.hits, 1)

    def test_refusal_is_not_cached_as_a_stale_exception(self) -> None:
        # Calling twice with a string that cannot be encoded must still
        # refuse both times, each time reporting the path of that specific
        # call -- proving no exception instance (bound to the first call's
        # path) leaked out of the cache on the second call.
        _artifact._encode_string_cached.cache_clear()
        surrogate = "\udead"

        with self.assertRaises(ArtifactVerificationError) as first:
            _artifact._string_bytes(surrogate, path="$/first")
        with self.assertRaises(ArtifactVerificationError) as second:
            _artifact._string_bytes(surrogate, path="$/second")

        self.assertEqual(first.exception.issue.code, "invalid.root-syntax")
        self.assertEqual(second.exception.issue.code, "invalid.root-syntax")
        self.assertEqual(first.exception.issue.path, "$/first")
        self.assertEqual(second.exception.issue.path, "$/second")
        self.assertIsNot(first.exception, second.exception)

        # The cached layer stores the *fact* of failure (a None sentinel), so
        # the second call is a cache hit -- but that sentinel is a plain
        # value, not the exception, which is why the path came out right
        # above instead of replaying the first call's path.
        info = _artifact._encode_string_cached.cache_info()
        self.assertEqual(info.misses, 1)
        self.assertEqual(info.hits, 1)

    def test_sort_key_refusal_is_not_cached_as_a_stale_exception(self) -> None:
        _artifact._sort_key_bytes_cached.cache_clear()
        surrogate = "\udead"

        with self.assertRaises(ArtifactVerificationError):
            _artifact._utf16_sort_key(surrogate)
        with self.assertRaises(ArtifactVerificationError):
            _artifact._utf16_sort_key(surrogate)

        info = _artifact._sort_key_bytes_cached.cache_info()
        self.assertEqual(info.misses, 1)
        self.assertEqual(info.hits, 1)


class ArtifactTests(unittest.TestCase):
    def test_unknown_product_kind_is_admitted(self) -> None:
        files, _ = artifact_files()
        admitted = admit_artifact(MemorySource(files))
        self.assertEqual(admitted.root["kind"], "test-artifact")
        self.assertEqual(admitted.member_count, 1)

    def test_producer_identity_uses_git_or_published_digest(self) -> None:
        identities = (
            "git:https://example.test/product@" + "1" * 40,
            "git:https://example.test/product@" + "2" * 64,
            "oci://registry.example/product@sha256:" + "3" * 64,
            "https://files.example.test/product.whl#sha256=" + "4" * 64,
            "pkg:pypi/product@1.0.0?checksum=sha256:" + "5" * 64,
        )
        for identity in identities:
            with self.subTest(identity=identity):
                root = build_artifact_root(
                    kind="identity-test",
                    spec={},
                    producer=Producer(
                        "test-product",
                        identity,
                        "urn:test:verifier",
                        "1",
                        identity,
                    ),
                )
                self.assertEqual(root["producer"]["implementationId"], identity)

        for identity in (
            "git:https://example.test/product@" + "6" * 41,
            "urn:test:sha256:not-a-published-digest",
        ):
            with self.subTest(identity=identity), self.assertRaises(
                ArtifactVerificationError
            ):
                build_artifact_root(
                    kind="identity-test",
                    spec={},
                    producer=Producer(
                        "test-product",
                        identity,
                        "urn:test:verifier",
                        "1",
                        identity,
                    ),
                )

    def test_publication_identity_does_not_change_logical_identity(self) -> None:
        first = build_artifact_root(
            kind="test-artifact", spec={"profile": "1"}, producer=producer("1")
        )
        second = build_artifact_root(
            kind="test-artifact", spec={"profile": "1"}, producer=producer("3")
        )
        self.assertEqual(first["logicalId"], second["logicalId"])
        self.assertNotEqual(first["artifactDigest"], second["artifactDigest"])

    def test_inputs_sort_by_role_and_logical_digest(self) -> None:
        first = ArtifactInput("source", "urn:first:" + "b" * 64, "sha256:" + "1" * 64)
        second = ArtifactInput("source", "urn:second:" + "a" * 64, "sha256:" + "2" * 64)
        root = build_artifact_root(
            kind="test-artifact",
            spec={},
            producer=producer(),
            inputs=(first, second),
        )
        self.assertEqual(
            [value["logicalId"] for value in root["inputs"]],
            [second.logical_id, first.logical_id],
        )

    def test_missing_extra_and_changed_members_fail_closed(self) -> None:
        files, _ = artifact_files()
        missing = dict(files)
        missing.pop("records/a.jsonl")
        self.assertEqual(
            verify_artifact(MemorySource(missing)).code, "invalid.membership-missing"
        )
        extra = dict(files, extra=b"x")
        self.assertEqual(
            verify_artifact(MemorySource(extra)).code, "invalid.membership-extra"
        )
        changed = dict(files)
        changed["records/a.jsonl"] = b"changed"
        self.assertEqual(
            verify_artifact(MemorySource(changed)).code, "invalid.member-digest"
        )

    def test_immutable_provider_receipt_avoids_payload_download(self) -> None:
        files, _ = artifact_files()
        source = ReceiptMemorySource(files)

        self.assertEqual(verify_artifact(source).code, "valid")
        self.assertEqual(
            source.opened,
            [ROOT_OBJECT_KEY, "manifests/all.json"],
        )

    def test_immutable_provider_receipt_must_match_exact_member(self) -> None:
        files, _ = artifact_files()
        payload = files["records/a.jsonl"]
        wrong = ImmutableMemberReceipt(
            object_key="records/a.jsonl",
            byte_size=len(payload),
            sha256="sha256:" + "f" * 64,
            version_id="version:wrong-bytes",
        )
        source = ReceiptMemorySource(
            files,
            receipt_overrides={"records/a.jsonl": wrong},
        )

        self.assertEqual(verify_artifact(source).code, "invalid.member-digest")
        self.assertNotIn("records/a.jsonl", source.opened)

    def test_immutable_provider_receipt_refuses_unversioned_object(self) -> None:
        with self.assertRaisesRegex(
            ArtifactVerificationError,
            "non-null immutable provider version",
        ):
            ImmutableMemberReceipt(
                object_key="records/a.jsonl",
                byte_size=1,
                sha256="sha256:" + "f" * 64,
                version_id="null",
            )

    def test_immutable_provider_receipt_supports_etag_for_unversioned_create_only_stores(
        self,
    ) -> None:
        files, _ = artifact_files()
        payload = files["records/a.jsonl"]
        etag_receipt = ImmutableMemberReceipt(
            object_key="records/a.jsonl",
            byte_size=len(payload),
            sha256=sha256_digest(payload),
            etag='"d41d8cd98f00b204e9800998ecf8427e-2"',
        )
        self.assertIsNone(etag_receipt.version_id)
        self.assertEqual(etag_receipt.etag, '"d41d8cd98f00b204e9800998ecf8427e-2"')
        source = ReceiptMemorySource(
            files,
            receipt_overrides={"records/a.jsonl": etag_receipt},
        )
        self.assertIsInstance(source, ReceiptMemberSource)
        self.assertEqual(verify_artifact(source).code, "valid")
        self.assertEqual(source.opened, [ROOT_OBJECT_KEY, "manifests/all.json"])

        # Both version_id and etag supplied together are accepted and validated.
        both = ImmutableMemberReceipt(
            object_key="records/a.jsonl",
            byte_size=len(payload),
            sha256=sha256_digest(payload),
            version_id="v1",
            etag="d41d8cd98f00b204e9800998ecf8427e",
        )
        self.assertEqual((both.version_id, both.etag), ("v1", "d41d8cd98f00b204e9800998ecf8427e"))

        # Neither version_id nor etag is refused.
        with self.assertRaises(ArtifactVerificationError) as missing_identity:
            ImmutableMemberReceipt(
                object_key="records/a.jsonl",
                byte_size=1,
                sha256="sha256:" + "f" * 64,
            )
        self.assertEqual(missing_identity.exception.issue.code, "invalid.schema")

        # Invalid version_id is still refused even when a valid etag is supplied.
        with self.assertRaisesRegex(
            ArtifactVerificationError,
            "non-null immutable provider version",
        ):
            ImmutableMemberReceipt(
                object_key="records/a.jsonl",
                byte_size=1,
                sha256="sha256:" + "f" * 64,
                version_id="null",
                etag='"abc"',
            )

        # Invalid etag values are refused even when a valid version_id is supplied.
        for bad_etag in ("", '""', '"', "null", '"null"', 'W/"abc"', "w/abc", "has space"):
            with self.subTest(etag=bad_etag), self.assertRaises(ArtifactVerificationError) as err:
                ImmutableMemberReceipt(
                    object_key="records/a.jsonl",
                    byte_size=1,
                    sha256="sha256:" + "f" * 64,
                    version_id="v1",
                    etag=bad_etag,
                )
            self.assertEqual(err.exception.issue.code, "invalid.schema")

    def test_receipt_member_source_none_falls_back_to_streaming_and_invalid_type_fails(
        self,
    ) -> None:
        files, _ = artifact_files()
        fallback = ReceiptMemorySource(files, receipt_overrides={"records/a.jsonl": None})
        self.assertEqual(verify_artifact(fallback).code, "valid")
        self.assertIn("records/a.jsonl", fallback.opened)

        corrupt_files = dict(files)
        corrupt_files["records/a.jsonl"] = b"tampered"
        corrupt_fallback = ReceiptMemorySource(
            corrupt_files, receipt_overrides={"records/a.jsonl": None}
        )
        self.assertEqual(verify_artifact(corrupt_fallback).code, "invalid.member-digest")

        bad_type = ReceiptMemorySource(files, receipt_overrides={"records/a.jsonl": "not-a-receipt"})
        self.assertEqual(verify_artifact(bad_type).code, "invalid.member-digest")
        self.assertNotIn("records/a.jsonl", bad_type.opened)

    def test_external_blob_uses_injected_digest_source(self) -> None:
        files, blobs = artifact_files(external=True)
        self.assertEqual(
            verify_artifact(MemorySource(files)).code, "invalid.membership-missing"
        )
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=MemorySource(blobs)).code,
            "valid",
        )

    def test_receipt_blob_source_verifies_external_blob_without_downloading_body(
        self,
    ) -> None:
        files, blobs = artifact_files(external=True)
        (blob_ref,) = blobs

        for use_etag in (True, False):
            with self.subTest(use_etag=use_etag):
                blob_source = ReceiptMemoryBlobSource(blobs, use_etag=use_etag)
                self.assertIsInstance(blob_source, ReceiptBlobSource)
                self.assertEqual(
                    verify_artifact(MemorySource(files), blob_source=blob_source).code,
                    "valid",
                )
                self.assertEqual(blob_source.opened, [])

        # Mismatched size or ref fails closed without opening the body.
        wrong_size = ReceiptMemoryBlobSource(
            blobs,
            receipt_overrides={
                blob_ref: ImmutableBlobReceipt(
                    blob_ref=blob_ref, byte_size=len(blobs[blob_ref]) + 1, etag='"abc"'
                )
            },
        )
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=wrong_size).code,
            "invalid.member-digest",
        )
        self.assertEqual(wrong_size.opened, [])

        wrong_ref = ReceiptMemoryBlobSource(
            blobs,
            receipt_overrides={
                blob_ref: ImmutableBlobReceipt(
                    blob_ref="sha256:" + "0" * 64,
                    byte_size=len(blobs[blob_ref]),
                    etag='"abc"',
                )
            },
        )
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=wrong_ref).code,
            "invalid.member-digest",
        )
        self.assertEqual(wrong_ref.opened, [])

        # Missing blob raises MemberNotFoundError -> invalid.membership-missing.
        missing = ReceiptMemoryBlobSource({})
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=missing).code,
            "invalid.membership-missing",
        )

        # Returning None falls back to streaming open() + SHA-256 verification.
        fallback = ReceiptMemoryBlobSource(blobs, receipt_overrides={blob_ref: None})
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=fallback).code,
            "valid",
        )
        self.assertEqual(fallback.opened, [blob_ref])

        corrupt_fallback = ReceiptMemoryBlobSource(
            {blob_ref: b"tampered"}, receipt_overrides={blob_ref: None}
        )
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=corrupt_fallback).code,
            "invalid.member-digest",
        )

        # Returning a non-receipt fails closed.
        bad_type = ReceiptMemoryBlobSource(blobs, receipt_overrides={blob_ref: "bad"})
        self.assertEqual(
            verify_artifact(MemorySource(files), blob_source=bad_type).code,
            "invalid.member-digest",
        )
        self.assertEqual(bad_type.opened, [])

        # Schema validation on ImmutableBlobReceipt itself.
        with self.assertRaises(ArtifactVerificationError) as no_id:
            ImmutableBlobReceipt(blob_ref=blob_ref, byte_size=1)
        self.assertEqual(no_id.exception.issue.code, "invalid.schema")
        with self.assertRaises(ArtifactVerificationError) as null_ver:
            ImmutableBlobReceipt(blob_ref=blob_ref, byte_size=1, version_id="null")
        self.assertEqual(null_ver.exception.issue.code, "invalid.schema")
        with self.assertRaises(ArtifactVerificationError) as bad_etag:
            ImmutableBlobReceipt(blob_ref=blob_ref, byte_size=1, etag='""')
        self.assertEqual(bad_etag.exception.issue.code, "invalid.schema")

    def test_iter_member_descriptors_uses_cached_descriptors_without_reopening_manifest(
        self,
    ) -> None:
        files, _ = artifact_files()
        source = ReceiptMemorySource(files)
        admitted = admit_artifact(source)
        self.assertEqual(source.opened, [ROOT_OBJECT_KEY, "manifests/all.json"])
        self.assertIsNotNone(admitted.member_descriptors)
        self.assertEqual(len(admitted.member_descriptors or ()), 1)

        first = list(iter_member_descriptors(admitted, source))
        second = list(iter_member_descriptors(admitted, source))
        self.assertEqual(first, second)
        self.assertEqual(first, list(admitted.member_descriptors or ()))
        # Manifest was NOT re-opened on repeated descriptor iterations.
        self.assertEqual(source.opened, [ROOT_OBJECT_KEY, "manifests/all.json"])

        # A stricter manifest_byte_limit still enforces invalid.limit.
        with self.assertRaises(ArtifactVerificationError) as limit_error:
            list(iter_member_descriptors(admitted, source, manifest_byte_limit=10))
        self.assertEqual(limit_error.exception.issue.code, "invalid.limit")

        # Exceeding the cache limit leaves member_descriptors=None and falls back to streaming.
        with patch.object(_artifact, "DEFAULT_MEMBER_DESCRIPTOR_CACHE_LIMIT", 0):
            uncached_source = ReceiptMemorySource(files)
            uncached = admit_artifact(uncached_source)
            self.assertIsNone(uncached.member_descriptors)
            self.assertEqual(
                uncached_source.opened, [ROOT_OBJECT_KEY, "manifests/all.json"]
            )
            streamed = list(iter_member_descriptors(uncached, uncached_source))
            self.assertEqual(streamed, first)
            self.assertEqual(
                uncached_source.opened,
                [ROOT_OBJECT_KEY, "manifests/all.json", "manifests/all.json"],
            )

    def test_known_limit_evidence_must_resolve(self) -> None:
        files, _ = artifact_files()
        manifest = parse_canonical_json(files["manifests/all.json"])
        evidence = manifest["members"][0]["sha256"]
        root = parse_canonical_json(files[ROOT_OBJECT_KEY])
        reference = MemberManifestReference.from_dict(
            root["memberManifests"][0], path="test/reference"
        )
        valid = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(reference,),
            known_limits=(
                KnownLimit("partial-evidence", "records", "Only one row", (evidence,)),
            ),
        )
        files[ROOT_OBJECT_KEY] = canonical_json_bytes(valid)
        self.assertEqual(verify_artifact(MemorySource(files)).code, "valid")

        invalid = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(reference,),
            known_limits=(
                KnownLimit(
                    "partial-evidence",
                    "records",
                    "Unknown evidence",
                    ("sha256:" + "f" * 64,),
                ),
            ),
        )
        files[ROOT_OBJECT_KEY] = canonical_json_bytes(invalid)
        self.assertEqual(verify_artifact(MemorySource(files)).code, "invalid.schema")

    def test_local_sources_refuse_symlinked_members(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "real").write_bytes(b"x")
            (root / "link").symlink_to("real")
            with self.assertRaises(ArtifactVerificationError):
                tuple(LocalMemberSource(root).keys())

    def test_local_blob_source_uses_digest_address(self) -> None:
        payload = b"blob"
        digest = sha256_digest(payload)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sha256" / digest.removeprefix("sha256:")
            target.parent.mkdir()
            target.write_bytes(payload)
            with LocalBlobSource(Path(directory)).open(digest) as stream:
                self.assertEqual(stream.read(), payload)

    def test_local_blob_source_verifies_content_address_when_verify_on_open_enabled(
        self,
    ) -> None:
        payload = b"blob"
        digest = sha256_digest(payload)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blob_root = root / "blobs"
            target = blob_root / "sha256" / digest.removeprefix("sha256:")
            target.parent.mkdir(parents=True)
            target.write_bytes(payload)
            source = LocalBlobSource(blob_root, verify_on_open=True)
            self.assertTrue(source.verify_on_open)

            with source.open(digest) as stream:
                self.assertEqual(stream.read(), payload)

            target.write_bytes(b"evil")
            with self.assertRaises(ArtifactVerificationError) as changed:
                with source.open(digest):
                    pass
            self.assertEqual(changed.exception.issue.code, "invalid.member-digest")

            pinned_source = PinnedLocalDirectory(root).blob_source(
                "blobs", verify_on_open=True
            )
            with self.assertRaises(ArtifactVerificationError) as pinned_changed:
                with pinned_source.open(digest):
                    pass
            self.assertEqual(
                pinned_changed.exception.issue.code, "invalid.member-digest"
            )

    def test_local_blob_source_default_skips_prehash_and_admission_still_detects_corruption(
        self,
    ) -> None:
        files, blobs = artifact_files(external=True)
        (digest, payload) = next(iter(blobs.items()))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blob_root = root / "blobs"
            target = blob_root / "sha256" / digest.removeprefix("sha256:")
            target.parent.mkdir(parents=True)
            target.write_bytes(payload)

            source = LocalBlobSource(blob_root)
            self.assertFalse(source.verify_on_open)
            # Opening without reading must not silently pre-hash or seek the file.
            with patch.object(_artifact.hashlib, "sha256") as sha256_mock:
                with source.open(digest) as stream:
                    self.assertEqual(stream.tell(), 0)
                sha256_mock.assert_not_called()

            # admit_artifact streams and hashes the external blob once via _hash_member,
            # admitting valid bytes and rejecting corrupted bytes even when verify_on_open=False.
            self.assertEqual(
                verify_artifact(MemorySource(files), blob_source=source).code,
                "valid",
            )
            target.write_bytes(b"corrupted!!")
            with self.assertRaises(ArtifactVerificationError) as corrupted:
                admit_artifact(MemorySource(files), blob_source=source)
            self.assertEqual(corrupted.exception.issue.code, "invalid.member-digest")

    def test_pinned_local_directory_opens_child_member_and_blob_sources(self) -> None:
        payload = b"blob"
        digest = sha256_digest(payload)
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / "distribution"
            artifact = parent / "artifacts" / "child"
            artifact.mkdir(parents=True)
            (artifact / "member.txt").write_bytes(b"member")
            blob = parent / "blobs" / "sha256" / digest.removeprefix("sha256:")
            blob.parent.mkdir(parents=True)
            blob.write_bytes(payload)

            pinned = PinnedLocalDirectory(parent)
            member_source = pinned.member_source("artifacts/child")
            self.assertEqual(set(member_source.keys()), {"member.txt"})
            with member_source.open("member.txt") as stream:
                self.assertEqual(stream.read(), b"member")
            with pinned.blob_source("blobs").open(digest) as stream:
                self.assertEqual(stream.read(), payload)

    def test_pinned_local_directory_rejects_escape_and_linked_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "distribution"
            outside = root / "outside"
            parent.mkdir()
            outside.mkdir()
            (parent / "linked").symlink_to(outside, target_is_directory=True)

            pinned = PinnedLocalDirectory(parent)
            with self.assertRaises(ArtifactVerificationError) as escaped:
                pinned.member_source("../outside")
            self.assertEqual(escaped.exception.issue.code, "invalid.path")
            with self.assertRaises(ArtifactVerificationError) as linked:
                pinned.member_source("linked")
            self.assertEqual(linked.exception.issue.code, "invalid.path")

    def test_pinned_local_directory_checks_expected_identity_after_swap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "current"
            replacement = root / "replacement"
            parent.mkdir()
            replacement.mkdir()
            admitted = parent.stat()
            expected_identity = (admitted.st_dev, admitted.st_ino)
            replacement_state = replacement.stat()
            self.assertNotEqual(
                expected_identity,
                (replacement_state.st_dev, replacement_state.st_ino),
            )
            PinnedLocalDirectory(parent, expected_identity=expected_identity)

            parent.rename(root / "original")
            replacement.rename(parent)

            with self.assertRaisesRegex(
                MemberSourceError,
                "does not match its expected device and inode identity",
            ):
                PinnedLocalDirectory(parent, expected_identity=expected_identity)

    def test_pinned_child_sources_reject_parent_replacement(self) -> None:
        payload = b"blob"
        digest = sha256_digest(payload)

        def build_distribution(root: Path) -> None:
            artifact = root / "artifact"
            artifact.mkdir(parents=True)
            (artifact / "member.txt").write_bytes(b"member")
            blob = root / "blobs" / "sha256" / digest.removeprefix("sha256:")
            blob.parent.mkdir(parents=True)
            blob.write_bytes(payload)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "current"
            replacement = root / "replacement"
            build_distribution(parent)
            build_distribution(replacement)
            pinned = PinnedLocalDirectory(parent)
            member_source = pinned.member_source("artifact")
            blob_source = pinned.blob_source("blobs")

            parent.rename(root / "original")
            replacement.rename(parent)

            with self.assertRaisesRegex(MemberSourceError, "parent directory changed"):
                tuple(member_source.keys())
            with self.assertRaisesRegex(MemberSourceError, "parent directory changed"):
                with member_source.open("member.txt"):
                    pass
            with self.assertRaisesRegex(MemberSourceError, "parent directory changed"):
                with blob_source.open(digest):
                    pass

    def test_pinned_child_source_rejects_parent_symlink_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "current"
            replacement = root / "replacement"
            (parent / "artifact").mkdir(parents=True)
            (parent / "artifact" / "member.txt").write_bytes(b"member")
            (replacement / "artifact").mkdir(parents=True)
            (replacement / "artifact" / "member.txt").write_bytes(b"member")
            source = PinnedLocalDirectory(parent).member_source("artifact")

            parent.rename(root / "original")
            parent.symlink_to(replacement, target_is_directory=True)

            with self.assertRaises(ArtifactVerificationError) as linked:
                with source.open("member.txt"):
                    pass
            self.assertEqual(linked.exception.issue.code, "invalid.path")

    def test_local_directory_publication_is_atomic_and_no_replace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "candidate"
            destination = root / "published"
            source.mkdir()
            (source / "member.txt").write_bytes(b"candidate")

            publish_directory_no_replace(source, destination)

            self.assertFalse(source.exists())
            self.assertEqual((destination / "member.txt").read_bytes(), b"candidate")
            self.assertFalse((root / ".published.publish.lock").exists())

            replacement = root / "replacement"
            replacement.mkdir()
            (replacement / "member.txt").write_bytes(b"replacement")
            with self.assertRaises(FileExistsError):
                publish_directory_no_replace(replacement, destination)
            self.assertTrue(replacement.is_dir())
            self.assertEqual((destination / "member.txt").read_bytes(), b"candidate")

    def test_local_directory_publication_refuses_held_lock_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "candidate"
            destination = root / "published"
            source.mkdir()
            (source / "member.txt").write_bytes(b"candidate")
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError) as held:
                    publish_directory_no_replace(source, destination)
                self.assertEqual(held.exception.errno, errno.EWOULDBLOCK)
                self.assertTrue(source.is_dir())
                self.assertFalse(destination.exists())
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

            publish_directory_no_replace(source, destination)
            self.assertEqual((destination / "member.txt").read_bytes(), b"candidate")

    def test_pinned_parent_publishes_one_exact_child_without_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_parent = root / "staging"
            destination_parent = root / "artifacts"
            source = source_parent / "candidate"
            source.mkdir(parents=True)
            destination_parent.mkdir()
            (source / "member.txt").write_bytes(b"candidate")
            identity = (source.stat().st_dev, source.stat().st_ino)
            pinned_source = PinnedLocalDirectory(source_parent)
            pinned_destination = PinnedLocalDirectory(destination_parent)

            pinned_source.publish_child_directory_no_replace(
                "candidate",
                pinned_destination,
                "published",
                expected_source_identity=identity,
            )

            self.assertFalse(source.exists())
            self.assertEqual(
                (destination_parent / "published" / "member.txt").read_bytes(),
                b"candidate",
            )
            replacement = source_parent / "replacement"
            replacement.mkdir()
            with self.assertRaises(FileExistsError):
                pinned_source.publish_child_directory_no_replace(
                    "replacement",
                    pinned_destination,
                    "published",
                )

    def test_pinned_parent_moves_cleanup_child_and_checks_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "staging"
            session = staging / "session"
            session.mkdir(parents=True)
            identity = (session.stat().st_dev, session.stat().st_ino)
            pinned = PinnedLocalDirectory(staging)

            pinned.move_child_directory_no_replace(
                "session",
                pinned,
                "tombstone",
                expected_source_identity=identity,
            )

            self.assertFalse(session.exists())
            self.assertTrue((staging / "tombstone").is_dir())
            replacement = staging / "replacement"
            replacement.mkdir()
            with self.assertRaisesRegex(MemberSourceError, "source changed"):
                pinned.move_child_directory_no_replace(
                    "replacement",
                    pinned,
                    "other",
                    expected_source_identity=identity,
                )

    def test_descriptor_relative_child_operations_survive_parent_rename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "transactions"
            candidate = parent / "candidate"
            cleanup = parent / "cleanup"
            candidate.mkdir(parents=True)
            cleanup.mkdir()
            (candidate / "member.txt").write_bytes(b"candidate")
            candidate_identity = (candidate.stat().st_dev, candidate.stat().st_ino)
            cleanup_identity = (cleanup.stat().st_dev, cleanup.stat().st_ino)
            descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            retained = root / "retained"
            parent.rename(retained)
            parent.symlink_to(root / "outside", target_is_directory=True)
            try:
                publish_child_directory_no_replace(
                    descriptor,
                    descriptor,
                    "candidate",
                    "published",
                    expected_source_identity=candidate_identity,
                )
                move_child_directory_no_replace(
                    descriptor,
                    descriptor,
                    "cleanup",
                    "tombstone",
                    expected_source_identity=cleanup_identity,
                )
            finally:
                os.close(descriptor)

            self.assertEqual(
                (retained / "published" / "member.txt").read_bytes(),
                b"candidate",
            )
            self.assertTrue((retained / "tombstone").is_dir())
            self.assertTrue(parent.is_symlink())

    def test_admission_uses_in_memory_index_without_sqlite_and_preserves_close_semantics(
        self,
    ) -> None:
        files, _ = artifact_files()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "artifact"
            scratch = Path(directory) / "unused-scratch"
            for key, raw in files.items():
                target = root / key
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            with patch.object(
                sqlite3,
                "connect",
                side_effect=AssertionError("admission must not open a SQLite DB"),
            ):
                admitted = admit_artifact(
                    LocalMemberSource(root),
                    scratch_directory=scratch,
                )
            self.assertFalse(scratch.exists())
            states = admitted.local_member_states
            assert states is not None
            self.assertEqual(list(states), ["records/a.jsonl"])
            self.assertEqual(len(states), 1)
            self.assertEqual(
                states["records/a.jsonl"].size,
                len(files["records/a.jsonl"]),
            )
            self.assertEqual(
                states.get("records/a.jsonl"),
                states["records/a.jsonl"],
            )
            self.assertIsNone(states.get("records/missing.jsonl"))
            with self.assertRaises(KeyError):
                _ = states["records/missing.jsonl"]

            states.close()
            states.close()  # Idempotent close.
            with self.assertRaisesRegex(RuntimeError, "closed"):
                len(states)
            with self.assertRaisesRegex(RuntimeError, "closed"):
                list(states)
            with self.assertRaisesRegex(RuntimeError, "closed"):
                _ = states["records/a.jsonl"]

    def test_in_memory_admission_refuses_overlaps_duplicates_and_deterministic_missing(
        self,
    ) -> None:
        payload_a = b'{"id":"a"}\n'
        payload_b = b'{"id":"b"}\n'
        desc_a = describe_member_from_receipt(
            object_key="records/a.jsonl",
            role="records",
            media_type="application/jsonl",
            byte_size=len(payload_a),
            sha256=sha256_digest(payload_a),
            record_count=1,
        )
        desc_b = describe_member_from_receipt(
            object_key="records/b.jsonl",
            role="records",
            media_type="application/jsonl",
            byte_size=len(payload_b),
            sha256=sha256_digest(payload_b),
            record_count=1,
        )

        # 1. Duplicate payload across two manifests fails with invalid.manifest.
        ref1, raw1 = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="p1",
            object_key="manifests/p1.json",
            members=(desc_a,),
        )
        ref2, raw2 = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="p2",
            object_key="manifests/p2.json",
            members=(desc_a,),
        )
        overlap_root = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(ref1, ref2),
        )
        overlap_files = {
            ROOT_OBJECT_KEY: canonical_json_bytes(overlap_root),
            ref1.object_key: raw1,
            ref2.object_key: raw2,
            "records/a.jsonl": payload_a,
        }
        overlap_result = verify_artifact(MemorySource(overlap_files))
        self.assertEqual(overlap_result.code, "invalid.manifest")
        self.assertEqual(overlap_result.issues[0].path, "records/a.jsonl")

        # 2. Duplicate manifest object_key across distinct scopes fails with invalid.manifest.
        dup_m1, raw_m = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="p1",
            object_key="manifests/shared.json",
            members=(),
        )
        dup_m2, _ = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="p2",
            object_key="manifests/shared.json",
            members=(),
        )
        dup_manifest_root = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(dup_m1, dup_m2),
        )
        dup_manifest_result = verify_artifact(
            MemorySource(
                {
                    ROOT_OBJECT_KEY: canonical_json_bytes(dup_manifest_root),
                    "manifests/shared.json": raw_m,
                }
            )
        )
        self.assertEqual(dup_manifest_result.code, "invalid.manifest")
        self.assertEqual(dup_manifest_result.issues[0].path, "manifests/shared.json")

        # 3. Duplicate external blobRef across manifests fails with invalid.manifest.
        blob_desc = describe_member_from_receipt(
            blob_ref=sha256_digest(payload_a),
            role="records",
            media_type="application/jsonl",
            byte_size=len(payload_a),
            record_count=1,
        )
        bref1, braw1 = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="b1",
            object_key="manifests/b1.json",
            members=(blob_desc,),
        )
        bref2, braw2 = MemberManifestReference.for_members(
            scope_kind="partition",
            scope_id="b2",
            object_key="manifests/b2.json",
            members=(blob_desc,),
        )
        dup_blob_root = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(bref1, bref2),
        )
        dup_blob_result = verify_artifact(
            MemorySource(
                {
                    ROOT_OBJECT_KEY: canonical_json_bytes(dup_blob_root),
                    bref1.object_key: braw1,
                    bref2.object_key: braw2,
                }
            ),
            blob_source=MemorySource({sha256_digest(payload_a): payload_a}),
        )
        self.assertEqual(dup_blob_result.code, "invalid.manifest")
        self.assertEqual(dup_blob_result.issues[0].path, sha256_digest(payload_a))

        # 4. Duplicate key yielded by source.keys() fails with invalid.membership-extra,
        # and multiple missing files deterministically report the lowest object_key.
        both_ref, both_raw = MemberManifestReference.for_members(
            scope_kind="global",
            scope_id="all",
            object_key="manifests/all.json",
            members=(desc_a, desc_b),
        )
        both_root = build_artifact_root(
            kind="test-artifact",
            spec={"profile": "1"},
            producer=producer(),
            manifests=(both_ref,),
        )
        base_files = {
            ROOT_OBJECT_KEY: canonical_json_bytes(both_root),
            both_ref.object_key: both_raw,
            "records/a.jsonl": payload_a,
            "records/b.jsonl": payload_b,
        }

        class DuplicateKeySource(MemorySource):
            def keys(self) -> tuple[str, ...]:
                return (*super().keys(), "records/a.jsonl")

        dup_key_result = verify_artifact(DuplicateKeySource(base_files))
        self.assertEqual(dup_key_result.code, "invalid.membership-extra")
        self.assertEqual(dup_key_result.issues[0].path, "records/a.jsonl")

        missing_both = {
            ROOT_OBJECT_KEY: base_files[ROOT_OBJECT_KEY],
            both_ref.object_key: both_raw,
        }
        missing_result = verify_artifact(MemorySource(missing_both))
        self.assertEqual(missing_result.code, "invalid.membership-missing")
        self.assertEqual(missing_result.issues[0].path, "records/a.jsonl")


if __name__ == "__main__":
    unittest.main()
