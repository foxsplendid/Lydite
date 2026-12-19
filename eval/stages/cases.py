"""Three chronological snapshots and two real repair targets per project."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Story:
    repo: str
    package: str
    prefix: str
    bases: tuple[str, str]
    fixes: tuple[str, str]
    topic: str
    issues: tuple[str, str]
    modules: dict[str, tuple[str, ...]]
    probes: tuple[str, ...]

    @property
    def index(self):
        items = [(f"{self.package}/{module}.py", fn) for module, methods in self.modules.items() for fn in methods]
        return {chr(65 + i): item for i, item in enumerate(items)}

    @property
    def name(self):
        return self.package.split("/")[-1]


STORIES = (
    Story(
        "pypa/packaging", "src/packaging", "a716c52b5f3ca9b4a512f538b80ced8ee01b2775",
        ("1b66ec21f7d107a29955b2300806b0d5328b85bc", "a1f705642e50b79da6be83fb0f6149daa32fc7cc"),
        ("25b1f44e0e9e1a7ccce330c457ba64a74f973836", "b68980bcd1f6c824a2a154d8b0e8aa5e0a1faa02"),
        "Version selection and requirement intersections.",
        (
            "Some intersections drop every candidate although matching development or prerelease versions "
            "remain. In automatic mode decide fallback only after all constraints. Prefer matching finals "
            "when available. Preserve explicit True/False overrides, order, input objects, empty "
            "constraints and iterator behavior.",
            "Combining two arbitrary-equality requirements sometimes admits candidates that only satisfy "
            "one side. In particular, distinct zero-padded spellings must stay distinct for ===. Preserve "
            "equality and hashing for ordinary version operators, compatible releases and identical "
            "constraints.",
        ),
        {
            "requirements": (
                "Requirement.__init__", "Requirement.__eq__",
            ),
            "specifiers": (
                "Specifier.__eq__", "Specifier.__hash__", "Specifier._canonical_spec",
                "Specifier._compare_arbitrary", "Specifier._compare_equal", "Specifier.contains",
                "Specifier.filter", "SpecifierSet.__init__", "SpecifierSet.__and__", "SpecifierSet.__eq__",
                "SpecifierSet.contains", "SpecifierSet.filter", "_coerce_version",
            ),
            "utils": (
                "canonicalize_version",
            ),
            "version": (
                "Version.is_prerelease", "Version.__init__",
            ),
        },
        (
            "Filter <2a2 over 1, 2a1, 2a2 in automatic mode",
            "Filter >=1,<=3,!=3 over 0, 3a1, 4 in automatic mode",
            "Intersect ===1.0 and ===1.0.0 and filter both spellings",
            "Compare requirements demo==2 and demo==2.0",
            "Apply explicit prereleases=False to the empty constraint over 1a1, 1",
            "Filter >=1 over 2a1, 1.1, 2.1 in automatic mode",
        ),
    ),
    Story(
        "msiemens/tinydb", "tinydb", "7e5dc031b5326971241f8322c0a1d8e3b50acd1a",
        ("87e7ed360fa0cb64d166e3bbe35d0bfb15b4adeb", "10644a0e07ad180c5b756aba272ee6b0dbd12df8"),
        ("781fb6ca72ee9e26389d3c162854bbf1c570b15d", "dcf0a0137b62d5a2d7bfea842d60cc529ebfba2e"),
        "Query evaluation, caching and eviction.",
        (
            "Writing a second value under a populated key leaves stale data in the bounded result cache. "
            "The latest value must be read back and the updated key must become most recent. Keep "
            "eviction, mapping syntax and unbounded mode intact.",
            "Reusing a key whose cached result is empty can cause the wrong entry to be evicted by a "
            "later insertion. Treat every previously present key alike, including zero and empty "
            "containers. Preserve replacement, capacity, ordering and unbounded mode.",
        ),
        {
            "queries": (
                "Query.__eq__", "Query.__hash__", "Query._generate_test",
            ),
            "table": (
                "Table.__init__", "Table._read_table", "Table._update_table", "Table.clear_cache",
                "Table.get", "Table.search",
            ),
            "utils": (
                "LRUCache.__getitem__", "LRUCache.__init__", "LRUCache.__setitem__", "LRUCache.clear",
                "LRUCache.get", "LRUCache.lru", "LRUCache.set",
            ),
        },
        (
            "Search with a plain callable predicate",
            "Reassign a populated mapping key from 4 to 7 and read it",
            "Set keys x=0 and y=2, rewrite x=3, insert z=8 at capacity two, list recency",
            "Search with the same equality query twice",
            "Rewrite an existing positive entry using set at capacity two and read it",
            "Read x after inserting x and y, then insert z at capacity two, list recency",
        ),
    ),
    Story(
        "andialbrecht/sqlparse", "sqlparse", "149bebf06c788e93a9b0dbee0e5abbc8e347b8e6",
        ("e92a032c81d51a6645b4f8c32470481894818ba0", "acd8e5817b5be5f9b9a7b159c1bacc45179f4e44"),
        ("1a3bfbd50b82c05d9adcc51bacba059671dc1bc7", "5ca50a2ee9b39e9efeea33e01f132d628144fb69"),
        "Statement separation across dialects and nested blocks.",
        (
            "A WITH function whose body is enclosed by BEGIN and END breaks into several statements at "
            "its internal semicolons. Keep compound bodies intact. Keep ordinary statements, standalone "
            "BEGIN; transaction delimiters and procedures separable. Only split SQL text, never execute "
            "it.",
            "Transaction openers such as BEGIN TRANSACTION; now swallow subsequent statements. Support "
            "WORK, DEFERRED, IMMEDIATE and EXCLUSIVE modifiers too, including "
            "multiline and mixed case. Preserve compound bodies, ordinary splitting and standalone "
            "BEGIN;.",
        ),
        {
            "__init__": (
                "format", "parse", "parsestream", "split",
            ),
            "engine/filter_stack": (
                "FilterStack.run",
            ),
            "engine/statement_splitter": (
                "StatementSplitter.__init__", "StatementSplitter._change_splitlevel",
                "StatementSplitter._reset", "StatementSplitter.process",
            ),
            "lexer": (
                "Lexer.default_initialization", "Lexer.get_tokens", "Lexer.is_keyword", "tokenize",
            ),
        },
        (
            "Split a CREATE procedure with DROP TABLE IF EXISTS inside BEGIN/END followed by SELECT",
            "Split an inline WITH function with two statements inside BEGIN/END",
            "Split BEGIN TRANSACTION; SELECT 1; END TRANSACTION;",
            "Split two queries with semicolons inside a string literal",
            "Split standalone BEGIN; SELECT 2; COMMIT;",
            "Split a procedure containing a CASE expression followed by SELECT",
        ),
    ),
    Story(
        "marshmallow-code/marshmallow", "src/marshmallow", "c592536b649fab0bbfb4bc3f84b65577a13b8ca2",
        ("a578ed23092bd558acfbd9cd09a164108689326d", "0f073e6413f3ace8d44e3c7be55df02b696eb30f"),
        ("9f751e1cef943e2ca1a77f93d3483b4a171d4303", "94234acd1a98e5fd8b21ba3e8f78ac87a4996949"),
        "Schema loading, external field names and ordered hook execution.",
        (
            "Schema validator errors attached to an internal field name are reported under the wrong key. "
            "Follow the declared external data_key when set, even for declared fields excluded from the "
            "active set. Preserve schema-level and unknown names, empty aliases, nested errors, "
            "aggregation and list indices.",
            "When a collection post-load hook appends records, a later per-item hook requesting the "
            "original input silently drops the additions. Process each appended item with None as its "
            "original and preserve paired originals and existing hook ordering. Keep ordinary single "
            "loads and hooks that do not request originals working.",
        ),
        {
            "decorators": (
                "post_load", "set_hook", "validates_schema",
            ),
            "error_store": (
                "ErrorStore.store_error", "merge_errors",
            ),
            "exceptions": (
                "ValidationError.__init__", "ValidationError.normalized_messages",
            ),
            "fields": (
                "Field.deserialize",
            ),
            "schema": (
                "Schema._call_and_store", "Schema._deserialize", "Schema._do_load",
                "Schema._invoke_field_validators", "Schema._invoke_load_processors",
                "Schema._invoke_processors", "Schema._invoke_schema_validators", "Schema._run_validator",
                "Schema.load", "Schema.validate",
            ),
        },
        (
            "Load a sequence using Meta.many with no explicit many argument",
            "Run a schema-level validator that rejects an aliased field",
            "Append one row in a bulk post-load hook and collect item/original pairs",
            "Run integer field validation on invalid external input",
            "Raise a schema-wide validation error on a single input",
            "Run two rows through an item hook that requests original input",
        ),
    ),
)
