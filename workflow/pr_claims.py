"""Validate the exact issues a PR promises to close, independently of assignees."""

import re

from workflow import claims

LABEL = "claim-conflict"
MARKER = "<!-- obs-rust:pr-claim-check -->"
TITLE_MARKER = "<!-- obs-rust:pr-title-keyword -->"
TARGET = (
    r"(?:(?P<repo>[\w.-]+/[\w.-]+)?#(?P<number>\d+)"
    r"|https://github\.com/(?P<urlrepo>[\w.-]+/[\w.-]+)/issues/(?P<urlnumber>\d+))"
)
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+" + TARGET, re.IGNORECASE)
# `Refs #N` is the documented way to name an issue a PR does not complete.
REFS = re.compile(r"\brefs?\s*:?\s+" + TARGET, re.IGNORECASE)


def _matches(pattern, repo, text):
    # Examples in fenced code or inline code do not close GitHub issues.
    text = re.sub(r"```.*?```|`[^`\n]*`|<!--.*?-->", "", text or "", flags=re.S)
    return sorted(
        {
            (m["repo"] or m["urlrepo"] or repo, int(m["number"] or m["urlnumber"]))
            for m in pattern.finditer(text)
        }
    )


def references(repo, body):
    return _matches(CLOSING, repo, body)


def title_only(repo, pr):
    """Closing references in the PR title that the body does not name.

    GitHub links issues only from the body, so the merge does not close
    these (#38). A body that names the issue with `Refs` chose not to close
    it, which is fine; a bare `(#N)` in the body links nothing.
    """
    title = pr.get("title") or ""
    # GitHub titles a revert `Revert "<original title>"`: the original's
    # keyword names an issue the revert does not close (it is often closed).
    if title.startswith('Revert "'):
        return []
    body = pr.get("body")
    named = set(references(repo, body)) | set(_matches(REFS, repo, body))
    return [ref for ref in references(repo, title) if ref not in named]


def title_note(repo, refs):
    names = [_name(repo, r) for r in refs]
    fixes = ", ".join(f"`Fixes {n}`" for n in names)
    return (
        TITLE_MARKER
        + f"\nThe title has a closing keyword for {', '.join(names)}, but GitHub links "
        + "issues only from closing keywords in the PR body, so the merge will not close "
        + ("it" if len(refs) == 1 else "them")
        + f". Add {fixes} to the body, or `Refs` if this PR does not complete the issue. "
        + "This comment goes away when the body is fixed."
    )


def _name(repo, ref):
    target, number = ref
    return f"#{number}" if target == repo else f"{target}#{number}"


def exempt(files):
    return bool(files) and all(
        p.endswith(".md")
        or p.startswith(("docs/", "ci/", ".github/", "tests/"))
        or p in {"ci.toml", "local-gate.toml", "ci-attestations.yml"}
        for p in files
    )


def conflicts(gh, repo, pr):
    # A title-only keyword does not close the issue, but it says the author
    # means to: check its claim too, so the title cannot skip this check.
    refs = sorted(set(references(repo, pr.get("body"))) | set(title_only(repo, pr)))
    if not refs or exempt(gh.pr_files(repo, pr["number"])):
        return []
    reasons = []
    author = pr["user"]["login"]
    for target, number in refs:
        ref = f"{target}#{number}"
        try:
            issue = gh.issue(target, number)
        except (LookupError, RuntimeError):
            reasons.append(f"{ref} could not be read; verify the issue reference and access")
            continue
        if issue.closed:
            reasons.append(
                f"{ref} is closed (including duplicates); reference the open issue instead"
            )
        if "ready" not in issue.labels and not claims.is_p0(issue):
            reasons.append(f"{ref} is not ready")
        claim = claims.current_claim(issue)
        if claim is None:
            reasons.append(f"{ref} has no active claim")
        elif not claims.same(claim.user, author):
            reasons.append(f"{ref} is claimed by {claim.user}, not {author}")
        elif not any(
            claims.same(c.author, author)
            and (claims.CLAIM_RE.match(c.first_line()) or claims.TAKEOVER_RE.match(c.first_line()))
            and c.granted
            for c in issue.comments
        ):
            reasons.append(f"{ref} has no accepted Claiming: comment by {author}")
        if issue.open_blockers or issue.labels & {"decision-needed", "needs-investigation"}:
            reasons.append(f"{ref} has unresolved dependencies or investigation/decision work")
    return reasons
