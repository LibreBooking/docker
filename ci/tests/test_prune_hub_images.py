"""Tests of ci/prune_hub_images.py.

They need no registry and no network.
"""

# The name of a test says what it checks
# pylint: disable=missing-function-docstring
# A test gets a fixture through a parameter with the same name
# pylint: disable=redefined-outer-name

import collections
import dataclasses
import datetime
import io
import json
import pathlib
import typing

import pytest
import requests

import prune_hub_images as script

# URL -> an error status, or (content, `Link` header)
Answers = dict[str, int | tuple[script.Json, str]]

OLD = "2026-12-01T00:00:00.000000000Z"
NEW = "2026-12-14T00:00:00.000000000Z"
CUTOFF = datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)


def index(*digests: str) -> script.Json:
    return {"manifests": [{"digest": digest} for digest in digests]}


# A published image, as the builder leaves it in the registry: the tagged
# index, one platform index, and the image, attestation and signature.
MANIFESTS: dict[str, script.Json] = {
    "live-index": index("live-image", "live-attestation"),
    "live-platform-index": index("live-image", "live-attestation"),
    "live-image": {"layers": []},
    "live-attestation": {"layers": [], "subject": {"digest": "live-image"}},
    "live-signature": {"layers": [], "subject": {"digest": "live-attestation"}},
    # The same for an image that a newer build replaced. Its tagged index
    # is already deleted.
    "old-platform-index": index("old-image", "old-attestation"),
    "old-image": {"layers": []},
    "old-attestation": {"layers": [], "subject": {"digest": "old-image"}},
    "old-signature": {"layers": [], "subject": {"digest": "old-attestation"}},
}
TAGGED = {
    "develop": script.Manifest.from_dict(
        digest="live-index", content=MANIFESTS["live-index"]
    )
}
LIVE = ["live-index", "live-image", "live-attestation"]


def entry(
    digest: str, pushed: str = OLD, tags: tuple[str, ...] = (), media_type: str = ""
) -> script.ManifestMetadata:
    default = (
        script.INDEX_TYPES[0] if digest.endswith("index") else script.IMAGE_TYPES[0]
    )
    return script.ManifestMetadata(
        manifest_digest=digest,
        media_type=media_type or default,
        tags=list(tags),
        last_pushed=pushed,
        last_pulled=NEW,
        arch="",
        os="",
        size=1,
        total_size=1,
        source=None,
    )


def referrers(digest: str) -> list[str]:
    return [
        d for d, m in MANIFESTS.items() if m.get("subject", {}).get("digest") == digest
    ]


Fetch = collections.abc.Callable[[str], script.Json]


class FakeRegistry(script.Registry):
    """A registry that holds MANIFESTS."""

    def __init__(self, fetch: Fetch = MANIFESTS.__getitem__) -> None:
        super().__init__(repository="a/b", username="user", token="secret")
        self.fake_fetch = fetch

    def read_manifest(self, *, reference: str) -> script.Manifest:
        return script.Manifest.from_dict(
            digest=reference, content=self.fake_fetch(reference)
        )

    def find_referrers(self, *, digest: str) -> list[str]:
        return referrers(digest)


def classify(
    *entries: script.ManifestMetadata,
    fetch: Fetch = MANIFESTS.__getitem__,
) -> script.Report:
    """Sort the manifests in use by the tag, and `entries`."""
    listing = [entry(d) for d in LIVE] + list(entries)
    return script.classify(
        listing=listing, tagged=TAGGED, registry=FakeRegistry(fetch), cutoff=CUTOFF
    )


def digests(items: list[script.Item]) -> list[str]:
    return [item.digest for item in items]


def test_sorts_a_published_and_a_replaced_image() -> None:
    report = classify(*(entry(d) for d in MANIFESTS if d not in LIVE))

    assert sorted(digests(report.keep_in_use)) == sorted(LIVE)
    assert digests(report.keep_referrers) == ["live-signature"]
    assert digests(report.delete_indexes) == [
        "live-platform-index",
        "old-platform-index",
    ]
    assert digests(report.delete_manifests) == [
        "old-attestation",
        "old-image",
        "old-signature",
    ]
    assert not report.keep_too_recent
    assert not report.skipped


def test_an_index_is_deleted_before_an_index_that_it_contains() -> None:
    # The registry refuses the other order, and the program would stop
    report = classify(
        entry("a-inner-index", pushed="2026-12-01T00:00:00.1Z"),
        entry("b-outer-index", pushed="2026-12-01T00:00:00.25Z"),
    )

    assert digests(report.delete_indexes) == ["b-outer-index", "a-inner-index"]


def test_reads_no_manifest_when_nothing_is_uncertain() -> None:
    def fetch(digest: str) -> script.Json:
        raise AssertionError(f"{digest} was read, which counts as a pull")

    classify(*(entry(d) for d in MANIFESTS if d not in LIVE), fetch=fetch)


def test_a_signature_is_kept_when_the_list_lacks_its_attestation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        MANIFESTS,
        "extra-attestation",
        {"layers": [], "subject": {"digest": "live-image"}},
    )
    monkeypatch.setitem(
        MANIFESTS,
        "extra-signature",
        {"layers": [], "subject": {"digest": "extra-attestation"}},
    )

    report = classify(entry("extra-signature"))

    assert digests(report.keep_referrers) == ["extra-signature"]
    assert not report.delete_manifests


@pytest.mark.parametrize(
    ("index_entry", "group"),
    [
        (entry("old-platform-index", pushed=NEW), "keep_too_recent"),
        (entry("old-platform-index", pushed=""), "skipped"),
        (entry("old-platform-index", pushed="2026-00-00T.Z"), "skipped"),
        (entry("old-platform-index", tags=("8.0.0",)), "skipped"),
        (entry("old-platform-index", media_type="new/type"), "skipped"),
    ],
)
@pytest.mark.parametrize("index_first", [True, False])
def test_what_belongs_to_an_uncertain_index_is_kept(
    index_entry: script.ManifestMetadata, group: str, index_first: bool
) -> None:
    content = [entry(d) for d in ("old-image", "old-attestation", "old-signature")]

    report = classify(
        *([index_entry, *content] if index_first else [*content, index_entry])
    )

    assert sorted(digests(getattr(report, group))) == [
        "old-attestation",
        "old-image",
        "old-platform-index",
        "old-signature",
    ]
    assert not report.delete_indexes
    assert not report.delete_manifests


def test_an_error_while_reading_an_index_stops_the_sorting() -> None:
    def fetch(digest: str) -> script.Json:
        raise OSError(f"rate limit on {digest}")

    with pytest.raises(OSError, match="rate limit on old-platform-index"):
        classify(
            entry("live-signature"),
            entry("old-platform-index", pushed=NEW),
            fetch=fetch,
        )


def test_stops_when_the_list_lacks_a_manifest_in_use() -> None:
    listing = [entry("live-index"), entry("live-image"), entry("old-image")]

    with pytest.raises(ValueError, match="live-attestation"):
        script.classify(
            listing=listing, tagged=TAGGED, registry=FakeRegistry(), cutoff=CUTOFF
        )


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Answers:
    """The answers to send, for a test to fill in."""
    answers: Answers = {}

    def send(
        _: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: typing.Any,
    ) -> requests.Response:
        assert kwargs["timeout"], "a request without a timeout can hang"
        response = requests.Response()
        assert request.url
        response.request, response.url = request, request.url
        authorization = request.headers.get("Authorization", "")
        if request.url.startswith(script.REGISTRY_LOGIN):
            assert authorization.startswith("Basic ")
            answer: int | tuple[script.Json, str] = ({"token": "fresh"}, "")
        elif request.url == f"{script.HUB}/v2/auth/token":
            assert json.loads(request.body or "") == {
                "identifier": "user",
                "secret": "secret",
            }
            answer = ({"access_token": "fresh"}, "")
        elif authorization != "Bearer fresh":
            answer = 401
        else:
            answer = answers[request.url]
        if isinstance(answer, int):
            response.status_code = answer
        else:
            response.status_code = 200
            response.raw = io.BytesIO(json.dumps(answer[0]).encode())
            response.headers["Link"] = answer[1]
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return answers


REPOSITORY = f"{script.REGISTRY}/v2/a/b"


@pytest.fixture
def registry(
    answers: Answers,  # pylint: disable=unused-argument
) -> script.Registry:
    """A registry that gets `answers`, and does not use the network."""
    return script.Registry(repository="a/b", username="user", token="secret")


def test_referrers_follows_every_page(
    answers: Answers, registry: script.Registry
) -> None:
    answers[f"{REPOSITORY}/referrers/x"] = (
        index("one"),
        '</v2/a/b/referrers/x?p=2>; rel="next"',
    )
    answers[f"{REPOSITORY}/referrers/x?p=2"] = (index("two"), "")

    assert registry.find_referrers(digest="x") == ["one", "two"]


@pytest.mark.parametrize("answer", [{"errors": []}, {"manifests": {}}])
def test_referrers_without_a_list_of_manifests_raises(
    answers: Answers, registry: script.Registry, answer: script.Json
) -> None:
    answers[f"{REPOSITORY}/referrers/x"] = (answer, "")

    with pytest.raises(ValueError, match="no valid list of manifests"):
        registry.find_referrers(digest="x")


@pytest.mark.parametrize("status", [404, 429, 500])
def test_a_failed_lookup_raises(
    answers: Answers, registry: script.Registry, status: int
) -> None:
    answers[f"{REPOSITORY}/referrers/x"] = status
    answers[f"{REPOSITORY}/manifests/x"] = status

    with pytest.raises(requests.HTTPError):
        registry.find_referrers(digest="x")
    with pytest.raises(requests.HTTPError):
        registry.read_manifest(reference="x")


def test_logs_in_again_when_the_access_token_is_expired(
    answers: Answers, registry: script.Registry
) -> None:
    answers[f"{REPOSITORY}/manifests/x"] = ({"layers": []}, "")
    registry.session.auth = script.BearerAuth(access_token="expired")

    assert registry.read_manifest(reference="x").layers == []


def test_a_netrc_entry_does_not_replace_the_access_token(
    answers: Answers,
    registry: script.Registry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("default login someone password else\n", encoding="utf-8")
    monkeypatch.setenv("NETRC", str(netrc))
    answers[f"{REPOSITORY}/manifests/x"] = ({"layers": []}, "")

    assert registry.read_manifest(reference="x").layers == []


def test_hub_listing_follows_every_page(answers: Answers) -> None:
    url = f"{script.HUB}/v2/namespaces/a/repositories/b/manifests?page_size=100"
    one, two = (entry(f"sha256:{n * 64}") for n in "12")
    answers[url] = (
        {"manifests": [dataclasses.asdict(one)], "last_evaluated_key": "k/1"},
        "",
    )
    answers[f"{url}&last_evaluated_key=k%2F1"] = (
        {"manifests": [dataclasses.asdict(two)], "last_evaluated_key": None},
        "",
    )

    assert script.hub_listing(
        namespace="a", name="b", username="user", token="secret"
    ) == [one, two]


def test_hub_listing_refuses_what_is_not_a_digest(answers: Answers) -> None:
    url = f"{script.HUB}/v2/namespaces/a/repositories/b/manifests?page_size=100"
    answers[url] = ({"manifests": [{"manifest_digest": "latest"}]}, "")

    with pytest.raises(ValueError, match="'latest', which is not a digest"):
        script.hub_listing(namespace="a", name="b", username="user", token="secret")


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run main() on MANIFESTS, and record what it deletes."""
    digests: list[str] = []

    def delete(_: script.Registry, *, digest: str) -> bool:
        digests.append(digest)
        return True

    monkeypatch.setattr(
        script, "hub_listing", lambda **_: [entry(digest) for digest in MANIFESTS]
    )
    monkeypatch.setattr(script.Registry, "read_tags", lambda _: TAGGED)
    monkeypatch.setattr(
        script.Registry, "find_referrers", lambda _, digest: referrers(digest)
    )
    monkeypatch.setattr(script.Registry, "delete", delete)
    return digests


def run(monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    arguments = ["prune", "a/b", "-u", "user", "--token", "secret", *options]
    monkeypatch.setattr("sys.argv", arguments)
    return script.main()


def test_deletes_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, deleted: list[str]
) -> None:
    assert run(monkeypatch) == 0
    assert not deleted

    assert run(monkeypatch, "--delete") == 0
    # The indexes are first
    assert deleted == [
        "live-platform-index",
        "old-platform-index",
        "old-attestation",
        "old-image",
        "old-signature",
    ]


def test_deletes_nothing_when_a_tag_changes(
    monkeypatch: pytest.MonkeyPatch, deleted: list[str]
) -> None:
    moved = {
        "develop": script.Manifest.from_dict(
            digest="new-index", content=index("old-image")
        )
    }
    results = iter([TAGGED, moved])
    monkeypatch.setattr(script.Registry, "read_tags", lambda _: next(results))

    assert run(monkeypatch, "--delete") == 1
    assert not deleted


def test_deletes_nothing_when_the_registry_returns_no_tags(
    monkeypatch: pytest.MonkeyPatch, deleted: list[str]
) -> None:
    monkeypatch.setattr(script.Registry, "read_tags", lambda _: {})

    assert run(monkeypatch, "--delete") == 1
    assert not deleted


def test_a_refused_delete_raises(answers: Answers, registry: script.Registry) -> None:
    answers[f"{REPOSITORY}/manifests/gone"] = 404
    answers[f"{REPOSITORY}/manifests/refused"] = 403

    assert not registry.delete(digest="gone")
    with pytest.raises(ValueError, match="cannot delete refused: HTTP 403"):
        registry.delete(digest="refused")
