"""Delete the manifests of a Docker Hub repository that no tag uses.

Without --delete, the script only reports what it would delete.

The registry cannot list untagged manifests. The list comes from an
endpoint of the Docker Hub web site that is NOT in the published API
reference, so its format can change without notice:

    GET https://hub.docker.com/v2/namespaces/<ns>/repositories/<repo>/manifests

For that reason the list is never trusted to say what is in use. What to
keep is worked out from the registry itself: every tag, the index it
points to, the manifests of that index, and the attestations and
signatures that refer to any of these. The script stops when the list
does not contain what the tags use, because the list is then incomplete
or its format is not the expected one.

Docker Hub limits the number of manifests that an account can read per
hour. The script starts from what is in use and asks the registry what
refers to it, which does not count, instead of reading every manifest.

Needs the `requests` library.
"""

import argparse
import collections
import dataclasses
import datetime
import hashlib
import os
import re
import sys
import typing
import urllib.parse

import requests
import requests.auth

HUB = "https://hub.docker.com"
REGISTRY = "https://registry-1.docker.io"
REGISTRY_LOGIN = "https://auth.docker.io/token"
TIMEOUT_SECONDS = 30
MAX_AGE_HOURS = 365 * 24
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
IMAGE_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)

Json = dict[str, typing.Any]


@dataclasses.dataclass(kw_only=True, frozen=True)
# Docker Hub decides how many fields there are
# pylint: disable-next=too-many-instance-attributes
class ManifestMetadata:
    """What the list from Docker Hub says about a manifest.

    The fields have the names that Docker Hub uses.
    """

    manifest_digest: str
    media_type: str
    tags: list[str]
    # Not checked here: parse_time() tells whether a time is usable
    last_pushed: str
    last_pulled: str
    # Empty for an index and a signature, "unknown" for an attestation
    arch: str
    os: str
    # In bytes: the manifest itself, and everything that it refers to
    size: int
    total_size: int
    # Always null so far
    source: typing.Any


@dataclasses.dataclass(kw_only=True, frozen=True)
class Platform:
    """What an image runs on. Both are "unknown" for an attestation."""

    architecture: str | None
    os: str | None


@dataclasses.dataclass(kw_only=True, frozen=True)
class Descriptor:
    """A reference from a manifest to another manifest, a layer or a config.

    Only the digest is always there: the program needs nothing else.
    """

    digest: str
    media_type: str | None
    size: int | None
    platform: Platform | None
    annotations: dict[str, str]

    @classmethod
    def from_dict(cls, *, content: Json) -> typing.Self:
        """Create it from the JSON of a manifest."""
        platform = content.get("platform")
        return cls(
            digest=content["digest"],
            media_type=content.get("mediaType"),
            size=content.get("size"),
            platform=(
                Platform(
                    architecture=platform.get("architecture"), os=platform.get("os")
                )
                if platform
                else None
            ),
            annotations=content.get("annotations") or {},
        )


@dataclasses.dataclass(kw_only=True, frozen=True)
class Manifest:
    """A manifest, as read from the registry."""

    digest: str
    schema_version: int | None
    media_type: str | None
    # The content of an index. Empty for an image.
    manifests: list[Descriptor]
    # The content of an image. Empty for an index.
    config: Descriptor | None
    layers: list[Descriptor]

    @classmethod
    def from_dict(cls, *, digest: str, content: Json) -> typing.Self:
        """Create it from its JSON, which does not contain its own digest.

        What is not an index and not an image is an error: what it contains
        must not look like it is not in use.
        """
        if "manifests" not in content and "layers" not in content:
            raise ValueError("a manifest is not an index and not an image")
        config = content.get("config")
        return cls(
            digest=digest,
            schema_version=content.get("schemaVersion"),
            media_type=content.get("mediaType"),
            manifests=parse_index(content=content) if "manifests" in content else [],
            config=Descriptor.from_dict(content=config) if config else None,
            layers=[
                Descriptor.from_dict(content=layer)
                for layer in content.get("layers", [])
            ],
        )


@dataclasses.dataclass(kw_only=True, frozen=True)
class Item:
    """A manifest in the report, and why it is in its list."""

    digest: str
    reason: str


@dataclasses.dataclass(kw_only=True, frozen=True)
class Kept:
    """Why a manifest is not an orphan."""

    # The list of the report to put it in
    group: list[Item]
    reason: str


@dataclasses.dataclass
class Report:
    """The manifests of a repository, sorted by what would happen to them.

    The indexes would be deleted first: the registry refuses to delete a
    manifest that an index still references.
    """

    delete_indexes: list[Item] = dataclasses.field(default_factory=list)
    # Platform images, attestations and signatures
    delete_manifests: list[Item] = dataclasses.field(default_factory=list)

    keep_in_use: list[Item] = dataclasses.field(default_factory=list)
    keep_referrers: list[Item] = dataclasses.field(default_factory=list)
    keep_too_recent: list[Item] = dataclasses.field(default_factory=list)
    skipped: list[Item] = dataclasses.field(default_factory=list)


def status(*, message: str) -> None:
    """Say what the program is doing, with shortened digests.

    This goes to stderr, so that it stays out of a report that is saved.
    """
    message = re.sub(r"(sha256:[0-9a-f]{12})[0-9a-f]+", r"\1", message)
    print(message, file=sys.stderr, flush=True)


def parse_index(*, content: Json) -> list[Descriptor]:
    """Return the list of manifests of an index."""
    manifests = content.get("manifests")
    if not isinstance(manifests, list):
        raise ValueError("an index has no valid list of manifests")
    return [Descriptor.from_dict(content=manifest) for manifest in manifests]


def parse_time(*, text: typing.Any) -> datetime.datetime | None:
    """Return a time that has a time zone, or None when it is not valid."""
    try:
        time = datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return time if time.tzinfo else None


def manifests_in_use(*, tagged: dict[str, Manifest]) -> dict[str, str]:
    """Return the digests that the tags use, each with the reason why.

    Every tagged manifest is followed by its parts.
    """
    names: dict[str, list[str]] = {}
    for tag in sorted(tagged):
        names.setdefault(tagged[tag].digest, []).append(tag)

    in_use: dict[str, str] = {}
    for digest, tags in names.items():
        in_use[digest] = f"tag{'s' if len(tags) > 1 else ''} {', '.join(tags)}"
        for child in sorted(part.digest for part in tagged[tags[0]].manifests):
            if child not in names:
                in_use.setdefault(child, f"part of tag {tags[0]}")
    return in_use


def check_listing(
    *, entries: dict[str, ManifestMetadata], in_use: dict[str, str]
) -> None:
    """Raise an exception when it is not safe to work from the list."""
    if not in_use:
        # Everything would look like an orphan
        raise ValueError("the registry returned no tags")
    missing = sorted(set(in_use) - set(entries))
    if missing:
        raise ValueError(
            "the list from Docker Hub is incomplete or not understood: "
            f"it does not contain {missing[0]} ({in_use[missing[0]]})"
        )


def find_uncertain(
    *,
    entries: dict[str, ManifestMetadata],
    kept: dict[str, Kept],
    report: Report,
    cutoff: datetime.datetime,
) -> dict[str, Kept]:
    """Return the manifests that no tag uses, but that may not be orphans."""
    uncertain: dict[str, Kept] = {}
    for digest, entry in entries.items():
        if digest in kept:
            continue
        pushed = parse_time(text=entry.last_pushed)
        if entry.tags:
            uncertain[digest] = Kept(
                group=report.skipped,
                reason=f"the list says it has a tag ({', '.join(entry.tags)}), but "
                "no tag uses it now",
            )
        elif pushed is None:
            uncertain[digest] = Kept(
                group=report.skipped,
                reason=f"unusable push date {entry.last_pushed!r}",
            )
        elif entry.media_type not in INDEX_TYPES + IMAGE_TYPES:
            uncertain[digest] = Kept(
                group=report.skipped, reason=f"unknown type {entry.media_type}"
            )
        elif pushed >= cutoff:
            uncertain[digest] = Kept(
                group=report.keep_too_recent, reason=f"pushed {entry.last_pushed}"
            )
    return uncertain


def classify(
    *,
    listing: list[ManifestMetadata],
    tagged: dict[str, Manifest],
    registry: "Registry",
    cutoff: datetime.datetime,
) -> Report:
    """Sort the manifests of `listing` into a Report.

    `listing` holds the entries that Docker Hub returns. A lookup in
    `registry` that fails must raise an exception: what it leaves out can
    look like an orphan.

    A manifest pushed after `cutoff` is never reported as an orphan, and
    neither is what belongs to it: a running build pushes its platform
    images before it tags them.
    """
    # In the order of the digests, so that two reports are easy to compare
    entries = {
        entry.manifest_digest: entry
        for entry in sorted(listing, key=lambda entry: entry.manifest_digest)
    }
    in_use = manifests_in_use(tagged=tagged)
    check_listing(entries=entries, in_use=in_use)

    report = Report(
        keep_in_use=[
            Item(digest=digest, reason=reason) for digest, reason in in_use.items()
        ]
    )
    manifests = {manifest.digest: manifest for manifest in tagged.values()}
    kept = {
        digest: Kept(group=report.keep_in_use, reason=reason)
        for digest, reason in in_use.items()
    }

    def keep_related(*, digests: list[str], group: list[Item] | None) -> None:
        """Keep also what belongs to `digests`, in `group` or in their own."""
        pending = list(digests)
        done = 0
        while pending:
            parent = pending.pop()
            done += 1
            status(
                message=f"  {done} of {done + len(pending)}: {parent}  "
                f"{kept[parent].reason}"
            )
            reason = f"refers to {parent} ({kept[parent].reason})"
            related = [
                Item(digest=digest, reason=reason)
                for digest in registry.find_referrers(digest=parent)
            ]
            # Reading a manifest counts towards the pull limit, and an
            # image has no children: read only what can be an index.
            if parent not in manifests and (
                parent not in entries or entries[parent].media_type not in IMAGE_TYPES
            ):
                manifests[parent] = registry.read_manifest(reference=parent)
            if parent in manifests:
                related += [
                    Item(digest=part.digest, reason=f"part of {parent}")
                    for part in manifests[parent].manifests
                ]
            for item in related:
                if item.digest not in kept:
                    kept[item.digest] = Kept(
                        group=kept[parent].group if group is None else group,
                        reason=item.reason,
                    )
                    pending.append(item.digest)

    status(
        message=f"\nLooking up what belongs to the {len(in_use)} manifests in use "
        "by a tag"
    )
    keep_related(digests=list(in_use), group=report.keep_referrers)

    uncertain = find_uncertain(entries=entries, kept=kept, report=report, cutoff=cutoff)
    kept.update(uncertain)
    status(
        message=f"\nLooking up what belongs to the {len(uncertain)} manifests that "
        "are too recent or to check by hand"
    )
    keep_related(digests=list(uncertain), group=None)

    for digest, entry in entries.items():
        if digest in in_use:
            continue
        if digest in kept:
            kept[digest].group.append(Item(digest=digest, reason=kept[digest].reason))
            continue
        item = Item(digest=digest, reason=f"pushed {entry.last_pushed}")
        if entry.media_type in INDEX_TYPES:
            report.delete_indexes.append(item)
        else:
            report.delete_manifests.append(item)

    # An index can contain another one, and must then be deleted before it. It
    # is pushed after what it contains, so the newest index comes first.
    report.delete_indexes.sort(
        key=lambda item: datetime.datetime.fromisoformat(
            entries[item.digest].last_pushed
        ),
        reverse=True,
    )
    return report


def format_report(*, report: Report, cutoff: datetime.datetime) -> str:
    """Return the report as text."""
    limit = f"{cutoff:%Y-%m-%dT%H:%M:%SZ}"
    groups: list[tuple[str, list[Item] | None]] = [
        (f"=== To delete, in this order (pushed before {limit}) ===", None),
        ("1. Indexes that are not in use, newest first", report.delete_indexes),
        (
            "2. Images, attestations and signatures that are not in use",
            report.delete_manifests,
        ),
        ("=== To keep ===", None),
        ("Manifests in use by a tag", report.keep_in_use),
        ("Signatures and attestations of manifests in use", report.keep_referrers),
        (
            f"Too recent (pushed after {limit}), and what belongs to them",
            report.keep_too_recent,
        ),
        ("Skipped, to check by hand, and what belongs to them", report.skipped),
    ]
    lines = []
    for title, items in groups:
        lines.append("")
        if items is None:
            lines.append(title)
            continue
        lines.append(f"{title}: {len(items)}")
        for item in items:
            indent = "    " if item.reason.startswith("part of tag ") else "  "
            lines.append(f"{indent}{item.digest}  {item.reason}")
    return "\n".join(lines)


# `requests` needs a class here, and it has only one thing to do
# pylint: disable-next=too-few-public-methods
class BearerAuth(requests.auth.AuthBase):
    """Send an access token.

    With a plain `Authorization` header, `requests` would replace it by
    the login of a matching entry in the `.netrc` file of the user.
    """

    def __init__(self, *, access_token: str) -> None:
        self.access_token = access_token

    # `requests` calls this without a keyword
    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers["Authorization"] = f"Bearer {self.access_token}"
        return request


def hub_listing(
    *, namespace: str, name: str, username: str, token: str
) -> list[ManifestMetadata]:
    """Return the entries of all the manifests of a Docker Hub repository.

    A field that is missing is an error: the format has changed.
    """
    status(
        message=f"Getting the list of manifests of {namespace}/{name} from Docker Hub"
    )
    with requests.Session() as session:
        response = session.post(
            f"{HUB}/v2/auth/token",
            json={"identifier": username, "secret": token},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        session.auth = BearerAuth(access_token=response.json()["access_token"])

        fields = [field.name for field in dataclasses.fields(ManifestMetadata)]
        entries: list[ManifestMetadata] = []
        query = {"page_size": "100"}
        while True:
            response = session.get(
                f"{HUB}/v2/namespaces/{namespace}/repositories/{name}/manifests",
                params=query,
                timeout=TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            page = response.json()
            for entry in page["manifests"]:
                # Anything else, such as a tag, must never be deleted
                if not DIGEST.fullmatch(entry["manifest_digest"]):
                    raise ValueError(
                        "the list from Docker Hub contains "
                        f"{entry['manifest_digest']!r}, which is not a digest"
                    )
                entries.append(ManifestMetadata(**{key: entry[key] for key in fields}))
            status(message=f"  {len(entries)} manifests so far")
            if not page.get("last_evaluated_key"):
                return entries
            query["last_evaluated_key"] = page["last_evaluated_key"]


# Without `eq=False`, two connections with the same settings would be equal
@dataclasses.dataclass(kw_only=True, eq=False)
class Registry:
    """Access to one repository, through the standard registry API."""

    repository: str
    username: str
    # Not in the repr, so that printing the registry does not show it
    token: str = dataclasses.field(repr=False)
    can_delete: bool = False
    session: requests.Session = dataclasses.field(
        init=False, repr=False, default_factory=requests.Session
    )

    def __post_init__(self) -> None:
        self.session.headers["Accept"] = ", ".join(INDEX_TYPES + IMAGE_TYPES)

    def login(self) -> None:
        """Get an access token, which is valid for minutes."""
        # `*` is what the registry asks for to delete. Other tools, such as
        # skopeo, ask for the same.
        actions = "*" if self.can_delete else "pull"
        response = self.session.get(
            REGISTRY_LOGIN,
            params={
                "service": "registry.docker.io",
                "scope": f"repository:{self.repository}:{actions}",
            },
            auth=(self.username, self.token),
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        self.session.auth = BearerAuth(access_token=response.json()["token"])

    def send(self, *, method: str, url: str) -> requests.Response:
        """Return the answer, which can be an error. Log in when needed."""
        # A new session has no `auth`: login() sets it
        if self.session.auth is None:
            self.login()
        response = self.session.request(method=method, url=url, timeout=TIMEOUT_SECONDS)
        if response.status_code == requests.codes.unauthorized:
            # The access token is expired
            self.login()
            response = self.session.request(
                method=method, url=url, timeout=TIMEOUT_SECONDS
            )
        return response

    def get_pages(self, *, path: str) -> collections.abc.Iterator[Json]:
        """Yield every page of an answer that can have more than one."""
        url = f"{REGISTRY}/v2/{self.repository}/{path}"
        while url:
            response = self.send(method="GET", url=url)
            response.raise_for_status()
            yield response.json()
            following = response.links.get("next")
            url = urllib.parse.urljoin(url, following["url"]) if following else ""

    def read_manifest(self, *, reference: str) -> Manifest:
        """Return the manifest of a tag or digest.

        This counts towards the pull limit of Docker Hub. A missing manifest
        is an error: it was listed, so something changed or is out of date.
        """
        response = self.send(
            method="GET", url=f"{REGISTRY}/v2/{self.repository}/manifests/{reference}"
        )
        response.raise_for_status()
        # The digest of a manifest is the SHA-256 of its exact bytes
        digest = "sha256:" + hashlib.sha256(response.content).hexdigest()
        return Manifest.from_dict(digest=digest, content=response.json())

    def delete(self, *, digest: str) -> bool:
        """Delete a manifest. Return False when it is already gone."""
        response = self.send(
            method="DELETE", url=f"{REGISTRY}/v2/{self.repository}/manifests/{digest}"
        )
        if response.status_code == requests.codes.not_found:
            return False
        if not response.ok:
            raise ValueError(
                f"cannot delete {digest}: HTTP {response.status_code} {response.text}"
            )
        return True

    def find_referrers(self, *, digest: str) -> list[str]:
        """Return the digests of the manifests that refer to this one."""
        return [
            referrer.digest
            for page in self.get_pages(path=f"referrers/{digest}")
            for referrer in parse_index(content=page)
        ]

    def read_tags(self) -> dict[str, Manifest]:
        """Return every tag, with the manifest it points to."""
        tagged: dict[str, Manifest] = {}
        tags = [
            tag
            for page in self.get_pages(path="tags/list")
            for tag in page["tags"] or []
        ]
        status(message=f"\nReading the {len(tags)} tags")
        for number, tag in enumerate(tags, start=1):
            tagged[tag] = self.read_manifest(reference=tag)
            status(
                message=f"  {number} of {len(tags)}: {tagged[tag].digest}  tag {tag}"
            )
        return tagged


def delete_orphans(
    *, registry: Registry, report: Report, tagged: dict[str, Manifest]
) -> None:
    """Delete what the report says. Stop at the first failure."""
    digests = [item.digest for item in report.delete_indexes + report.delete_manifests]
    if not digests:
        print("\nThere is nothing to delete.")
        return

    status(message="\nChecking that no tag changed")
    if registry.read_tags() != tagged:
        raise ValueError("a tag changed while the script was running: run it again")

    status(message=f"\nDeleting {len(digests)} manifests")
    deleted = gone = 0
    try:
        for number, digest in enumerate(digests, start=1):
            if registry.delete(digest=digest):
                deleted += 1
                note = ""
            else:
                gone += 1
                note = "  already gone"
            status(message=f"  {number} of {len(digests)}: {digest}{note}")
    finally:
        print(
            f"\nDeleted {deleted} of {len(digests)} manifests. "
            f"{gone} were already gone.",
            flush=True,
        )


def main() -> int:
    """Run the program. Return its exit status."""
    args = parse_args()
    namespace, _, name = args.repository.partition("/")
    registry = Registry(
        repository=args.repository,
        username=args.username,
        token=args.token,
        can_delete=args.delete,
    )
    now = datetime.datetime.now(datetime.UTC)
    cutoff = now - datetime.timedelta(hours=args.min_age_hours)

    try:
        # The list comes first: a tag that moves after it stops the script
        listing = hub_listing(
            namespace=namespace, name=name, username=args.username, token=args.token
        )
        tagged = registry.read_tags()
        report = classify(
            listing=listing, tagged=tagged, registry=registry, cutoff=cutoff
        )
        print(format_report(report=report, cutoff=cutoff), flush=True)
        if args.delete:
            delete_orphans(registry=registry, report=report, tagged=tagged)
        else:
            print("\nNothing was deleted. Add --delete to delete.")
    except (requests.RequestException, ValueError) as error:
        print(f"Stop: {error}", file=sys.stderr)
        return 1
    except (KeyError, TypeError) as error:
        print(f"Stop: an answer is not understood: {error!r}", file=sys.stderr)
        return 1
    return 0


@dataclasses.dataclass(kw_only=True)
class ProgramArgs:
    """The command line arguments, checked and converted."""

    repository: str
    username: str
    # Not in the repr, so that printing the arguments does not show it
    token: str = dataclasses.field(repr=False)
    min_age_hours: float
    delete: bool


def parse_args() -> ProgramArgs:
    """Parse the command line. Exit with a usage error when it is not valid."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n", maxsplit=1)[0],
        # Otherwise `--d` is enough to delete
        allow_abbrev=False,
    )
    parser.add_argument("repository", help="<namespace>/<repository> on Docker Hub")
    parser.add_argument("-u", "--username", required=True, help="Docker Hub account")
    token_group = parser.add_mutually_exclusive_group(required=True)
    token_group.add_argument(
        "--token-env-var",
        metavar="NAME",
        help="name of the environment variable that contains the access token "
        "of the account",
    )
    token_group.add_argument(
        "--token",
        help="the access token itself. Other users of the machine can see it in "
        "the process list, and the shell can save it in its history: prefer "
        "--token-env-var.",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=2,
        help="delete only what was pushed at least this many hours ago. This must "
        "be longer than a build takes (default: %(default)s)",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="delete what the report says. This cannot be undone. The access token "
        "needs the delete permission.",
    )

    args = parser.parse_args()
    namespace, _, name = args.repository.partition("/")
    if not namespace or not name or "/" in name:
        parser.error("the repository must be <namespace>/<repository>")
    if not 0 < args.min_age_hours <= MAX_AGE_HOURS:
        parser.error(f"--min-age-hours must be more than 0, up to {MAX_AGE_HOURS}")
    if args.token_env_var is not None:
        if args.token_env_var not in os.environ:
            parser.error(f"the environment variable {args.token_env_var!r} is not set")
        args.token = os.environ[args.token_env_var]
    if not args.token:
        parser.error("the access token is empty")
    del args.token_env_var
    return ProgramArgs(**vars(args))


if "__main__" == __name__:
    sys.exit(main())
