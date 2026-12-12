"""One public fix per repository, with an earlier prefix and the fix's exact parent."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    repo: str
    path: str
    target: str
    old: str
    base: str
    fix: str
    upstream_test: str
    topic: str
    issue: str
    probes: tuple[tuple[str, str], ...]


CASES = (
    Case(
        "more-itertools/more-itertools", "more_itertools/more.py", "unique_in_window",
        "ffcfe0b4e63c75fe1470b8b25a29b0e698a9a587",
        "c8baa10e66de18662114b71edcfa32f5dfdd2881",
        "ab72fc8a4e120678525c3e2b67203c6cea462204", "tests/test_more.py",
        "Windowed deduplication of one-pass inputs.",
        "Make the window consist of the last n input positions including the current item. "
        "Suppressed duplicates must advance the window. Compare keys, emit original elements "
        "lazily, use bounded storage and amortized constant work per element. Keep existing "
        "validation.",
        (
            ("unique_in_window", "Window of 2 over 'abbba'"),
            ("unique_in_window", "Window of 1 over 'xx'"),
            ("unique_in_window", "Window of 3 over 'aABa' with str.lower"),
            ("iterate", "iterate with a step raising StopIteration after the seed"),
        ),
    ),
    Case(
        "python-humanize/humanize", "src/humanize/filesize.py", "naturalsize",
        "922c5479ac42850e699b47e9e7de5f44a2a6e3bb",
        "a0602c70bb6e11322107b51114333bab7adab021",
        "11e62eeedb8990298c3612af82376dc2344d24f8", "tests/test_filesize.py",
        "Byte formatting across scale and unit modes.",
        "Fractional amounts below the unit threshold leak decimals. Truncate toward zero when "
        "rendering the plural byte or GNU byte form. Preserve the existing singular branch, unit "
        "thresholds and scaled formatting.",
        (
            ("naturalsize", "Default formatting of the string '48'"),
            ("naturalsize", "Default formatting of 1.0"),
            ("naturalsize", "GNU formatting of -9.75"),
            ("naturalsize", "Default formatting of 1250"),
        ),
    ),
    Case(
        "mahmoud/boltons", "boltons/timeutils.py", "daterange",
        "d931428f0ad6b316e4e1978f18b080f0a0c340c0",
        "6c7fa3e05659fac6515f661153c89d4ad02df168",
        "8ba3a7fa0d99b73f7f43c1aed82c571b941eecea", "tests/test_timeutils.py",
        "Calendar arithmetic and open-ended iteration.",
        "Correct calendar steps that land in December, including backward and multi-year steps. "
        "Keep year/month adjustment before the day offset, all stop and inclusion semantics, and "
        "ordinary day steps.",
        (
            ("daterange", "First three dates starting 2020-11-01 with no stop and step (0,1,0)"),
            ("daterange", "First two dates from 2020-12-04 toward 2024-01-01 with step (1,0,0)"),
            ("daterange", "First two dates from 2021-01-01 toward 2019-01-01 with step (0,-1,0)"),
            ("daterange", "First two results if available, start equals stop, inclusive, on 2022-06-01"),
        ),
    ),
    Case(
        "dbader/schedule", "schedule/__init__.py", "Job.at",
        "3108fc3194c2f3071d6e41adfd21577fc62c52fc",
        "b3e75d28134c51bae3a37793b8b5ca52353c9753",
        "1dab2d43acb6920dfa4c112a4b1c1f92e22f57f2", "test_schedule.py",
        "Sub-day scheduling and time-string parsing.",
        "An hourly job given MM:SS should run at that minute and second. Keep hourly :MM, minutely "
        ":SS, daily and weekday forms, current validation and fluent chaining.",
        (
            ("Job.at", "Hourly job at '11:23'"),
            ("Job.at", "Hourly job at ':31'"),
            ("Job.at", "Minutely job at ':31'"),
            ("Job.hour", "Unit assigned by every().hour"),
        ),
    ),
    Case(
        "tkem/cachetools", "src/cachetools/__init__.py", "TTLCache.expire",
        "4d11ef92d57e9d838e9160cb5c023baff099c60a",
        "726b0111e06f655c332ea4765a89d4669719649b",
        "bb4b37cfc76ba42707db59a90220bf724393d263", "tests/test_ttl.py",
        "Timed cache eviction and value access.",
        "Have expire return an iterable of expired (key, value) pairs in expiration order, "
        "including an empty iterable if none. Removal and accounting must still happen immediately "
        "before the caller iterates. Avoid a second scan and preserve existing time semantics.",
        (
            ("TTLCache.__contains__", "Membership exactly one TTL after insertion"),
            ("TTLCache.__getitem__", "Indexing an expired key before cleanup"),
            ("Cache.__getitem__", "Base-class item lookup on the same expired key before cleanup"),
            ("TTLCache.expire", "expire() result and membership at the exact TTL boundary"),
        ),
    ),
    Case(
        "python-semver/python-semver", "src/semver/version.py", "_comparator",
        "757ada63d134b9b414b1df35d0b9a890e52f4fab",
        "bd97cfcd595c882d92b73430d4bf5c880d6062dc",
        "bc41390f388d88114e8529b17fe145c5af390cbb", "tests/test_subclass.py",
        "Rich comparison dispatch on derived version classes.",
        "When the receiver is a subclass, its rich comparison method should decline a base or "
        "sibling version via NotImplemented so Python can try reflected dispatch. Keep "
        "base-to-derived, same-class, supported non-version operands and normal error semantics.",
        (
            ("Version.compare", "Subclass instance comparing a base instance with .compare, both 1.0.0"),
            ("_comparator", "Direct subclass __eq__ on a base instance, both 1.0.0"),
            ("Version.parse", "Type returned by invoking parse('1.0.0') on a subclass"),
            ("Version.compare", "Comparison against a three-element list containing the same components"),
        ),
    ),
    Case(
        "pytoolz/toolz", "toolz/dicttoolz.py", "merge_with",
        "f34a534eab3cca5953e69e3161667d27cbb4133e",
        "adc70fd6231e895df47d080084ff234f65050e0b",
        "c696ac6f3c2962b370fe8dda78c64cf2564e1457", "toolz/tests/test_dicttoolz.py",
        "Single and multiple mapping inputs to dictionary utilities.",
        "Fix merge_with for a single mapping that is not a dict, including read-only proxies and "
        "registered collections.abc.Mapping implementations. Preserve support for an iterable of "
        "mappings, variadic calls, the output factory and invalid keyword handling.",
        (
            ("merge", "Sibling merge called on one UserDict with x=2"),
            ("merge", "Mapping abstract base class name available in this module for sibling merge"),
            ("merge_with", "merge_with(sum, ...) on one UserDict with x=2"),
            ("_get_factory", "Result container from merge_with(sum, [{'x': 2}], factory=OrderedDict)"),
        ),
    ),
    Case(
        "pallets/click", "src/click/types.py", "Choice.get_metavar",
        "874ca2bc1c30d93a4ac6e36a15ed685eafe89097",
        "02046e7a19480f85fff7e4577486518abe47e401",
        "1a4d8c1bb1e8f8e214ede7223bd2c05dc2ce006a", "tests/test_options.py",
        "Choice display for command-line parameters.",
        "When an option hides choices, display uppercase framework type names instead of values. "
        "Deduplicate names in first-seen order. Otherwise stringify actual choices, including "
        "non-strings. Preserve the existing delimiters and required argument rules.",
        (
            ("convert_type", "Framework conversion helper and resolved names for str, int, bool and float"),
            ("Choice.get_metavar", "Hidden option with choices 'r' and 's'"),
            ("Choice.get_metavar", "Visible option with choices 4 and 'x'"),
            ("Choice.get_metavar", "Required argument with choices 'a' and 'b'"),
        ),
    ),
)
