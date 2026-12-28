"""Generate release notes from all commits since a given date, tag, or SHA.

Unlike release_notes.py (which compares two GitHub releases), this script lets you
pick any anchor — a date, a tag, or a commit SHA — and summarizes everything
committed on a branch since then.
"""

import os
import re
import sys
import time
import requests
from typing import List, Dict, Optional
from datetime import datetime, timezone
from rich.console import Console
from rich.markdown import Markdown
from dotenv import load_dotenv
from pathlib import Path

from release_notes import (
    GITHUB_API_BASE,
    sanitize_filename,
    summarize_commit,
    save_changelog_with_details,
    interactive_qa_session,
)
from completion import get_completion

env_path = Path('.') / '.env'
load_dotenv(dotenv_path=env_path)

console = Console()

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
if not GITHUB_TOKEN:
    raise ValueError("GITHUB_TOKEN not found. Set it in your environment or in .env (supports GH_TOKEN too).")

HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "gpt-commit-summarizer",
}


def _gh_get(url: str, params: Optional[Dict] = None, timeout: int = 30, retries: int = 3) -> requests.Response:
    """GET with auth-retry on 401 and backoff retry on timeouts/connection errors."""
    last_error: Optional[Exception] = None
    for attempt in range(retries):
        try:
            response = requests.get(url, headers=HEADERS, params=params, timeout=timeout)
            if response.status_code == 401:
                retry_headers = dict(HEADERS)
                retry_headers["Authorization"] = f"token {GITHUB_TOKEN}"
                response = requests.get(url, headers=retry_headers, params=params, timeout=timeout)
            return response
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_error = e
            if attempt < retries - 1:
                wait = 2 * (2 ** attempt)
                console.print(f"GitHub request timed out, retrying in {wait}s (attempt {attempt + 2}/{retries})...")
                time.sleep(wait)
    raise last_error


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)


def resolve_anchor_to_date(repository: str, anchor: str) -> str:
    """Resolve a date, tag, or commit SHA to an ISO-8601 'since' timestamp.

    Returns a UTC ISO-8601 string suitable for the GitHub `since` query param.
    """
    # Already a date — normalize to full ISO timestamp
    if DATE_RE.match(anchor):
        if "T" in anchor:
            return anchor
        return f"{anchor}T00:00:00Z"

    # Try as tag: GET /repos/{repo}/git/refs/tags/{tag}
    # Fall through to commit resolution if not found.
    tag_url = f"{GITHUB_API_BASE}/{repository}/git/refs/tags/{anchor}"
    response = _gh_get(tag_url)
    commit_sha: Optional[str] = None
    if response.status_code == 200:
        ref = response.json()
        obj = ref.get("object", {})
        # Annotated tag → need to dereference
        if obj.get("type") == "tag":
            tag_obj = _gh_get(obj["url"]).json()
            commit_sha = tag_obj.get("object", {}).get("sha")
        else:
            commit_sha = obj.get("sha")

    if commit_sha is None and SHA_RE.match(anchor):
        commit_sha = anchor

    if commit_sha is None:
        raise ValueError(
            f"Could not resolve anchor '{anchor}' — not a YYYY-MM-DD date, existing tag, or valid SHA."
        )

    commit_url = f"{GITHUB_API_BASE}/{repository}/commits/{commit_sha}"
    commit_response = _gh_get(commit_url)
    if commit_response.status_code != 200:
        raise ValueError(
            f"Could not fetch commit {commit_sha}: {commit_response.status_code} {commit_response.text}"
        )
    commit_date = commit_response.json()["commit"]["committer"]["date"]
    console.print(f"Resolved anchor '{anchor}' → commit {commit_sha[:8]} at {commit_date}")
    # Add 1 second so we exclude the anchor commit itself
    dt = datetime.strptime(commit_date, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def list_commits_since(repository: str, since_iso: str, branch: str) -> List[Dict]:
    """Page through /repos/{repo}/commits?since=...&sha={branch} and collect all commits."""
    url = f"{GITHUB_API_BASE}/{repository}/commits"
    commits: List[Dict] = []
    page = 1
    per_page = 100

    while True:
        response = _gh_get(
            url,
            params={"since": since_iso, "sha": branch, "page": page, "per_page": per_page},
            timeout=30,
        )
        if response.status_code != 200:
            console.print(f"Failed to fetch commits: {response.status_code}\nBody: {response.text}")
            return []

        page_commits = response.json()
        if not page_commits:
            break

        commits.extend(page_commits)
        if len(page_commits) < per_page:
            break
        page += 1

    return commits


def enrich_with_diffs(repository: str, commits: List[Dict]) -> None:
    """Mutate each commit dict with a `detailed_diff` list of changed files."""
    total = len(commits)
    for i, commit in enumerate(commits, 1):
        if i == 1 or i % 10 == 0 or i == total:
            console.print(f"Fetching diff {i}/{total}...")
        commit_url = f"{GITHUB_API_BASE}/{repository}/commits/{commit['sha']}"
        try:
            response = _gh_get(commit_url, timeout=30)
        except requests.exceptions.RequestException as e:
            console.print(f"Warning: skipping diff for {commit['sha'][:8]} after retries: {e}")
            commit['detailed_diff'] = []
            continue
        if response.status_code == 200:
            commit['detailed_diff'] = response.json().get('files', [])
        else:
            console.print(
                f"Warning: failed to fetch commit {commit['sha']} details: "
                f"{response.status_code}\nBody: {response.text}"
            )
            commit['detailed_diff'] = []


def generate_changelog_from_commits(commits: List[Dict]) -> tuple[str, str, int, List[Dict]]:
    """Batch-summarize commits into a QA changelog and a user-facing changelog.

    Mirrors release_notes.generate_release_changelog but works on a raw commit list
    rather than a pair of release tags.
    """
    commit_count = len(commits)
    console.print(f"\nAnalyzing {commit_count} commits...")

    BATCH_SIZE = 10
    batched_summaries: List[str] = []
    current_batch: List[str] = []
    all_commit_details: List[Dict] = []

    for i, commit in enumerate(commits, 1):
        console.print(f"Processing commit {i}/{commit_count}")
        commit_info = summarize_commit(commit)
        if commit_info and commit_info['summary']:
            current_batch.append(commit_info['summary'])
            all_commit_details.append(commit_info)

        if len(current_batch) == BATCH_SIZE or i == commit_count:
            if current_batch:
                messages = [
                    {"role": "system", "content": """Please create an intermediate changelog summary for this batch of commits.
Group the changes into these categories:
🚀 New Features
✨ Improvements & Enhancements
🐛 Bug Fixes
🔧 Technical Changes

Keep the summaries concise but maintain all important details about functionality, testing needs, and impacts."""},
                    {"role": "user", "content": "\n".join(current_batch)}
                ]
                completion = get_completion(messages)
                if completion and completion.choices:
                    batched_summaries.append(completion.choices[0].message.content)
                current_batch = []

    qa_changelog = "Failed to generate changelog. Please try again with fewer commits or check the API connection."
    user_changelog = qa_changelog

    if batched_summaries:
        combined_batches = "\n\n=== BATCH SEPARATOR ===\n\n".join(batched_summaries)

        console.print("\nGenerating QA changelog...")
        qa_messages = [
            {"role": "system", "content": """Please create a final, comprehensive QA-focused changelog.
Group changes into:
🚀 New Features
✨ Improvements & Enhancements
🐛 Bug Fixes
🔧 Technical Changes

Include all technical details, file paths, testing considerations, and implementation notes.
This is for QA engineers and developers to understand every change."""},
            {"role": "user", "content": combined_batches}
        ]
        qa_completion = get_completion(qa_messages)
        if qa_completion and qa_completion.choices:
            qa_changelog = qa_completion.choices[0].message.content

        console.print("Generating user-facing changelog...")
        user_messages = [
            {"role": "system", "content": """Please create a user-facing changelog from these commit summaries.

Rules:
- Only include changes that are visible or meaningful to end users
- Omit internal refactors, dev tooling, CI/CD changes, test changes, and code cleanup
- Rephrase everything in plain, non-technical language focused on user benefit
- Use bold feature names followed by a description (e.g., "**Faster Search:** Results now load 2x faster")
- Group into these sections (omit empty sections):
  ### 🚀 New Features
  ### ✨ Improvements & Enhancements
  ### 🐛 Bug Fixes
- End with a brief 1-2 sentence summary paragraph
- Do NOT include any frontmatter, <Update> tags, or commit counts — just the markdown content"""},
            {"role": "user", "content": combined_batches}
        ]
        user_completion = get_completion(user_messages)
        if user_completion and user_completion.choices:
            user_changelog = user_completion.choices[0].message.content

    return qa_changelog, user_changelog, commit_count, all_commit_details


def main():
    repository = input("Enter repository (e.g., buildbetter-app/buildbetter-app): ").strip()
    anchor = input(
        "Enter the 'since' anchor — a date (YYYY-MM-DD), a tag, or a commit SHA: "
    ).strip()
    # This repository's published default branch is ``master``. Keep the
    # prompt aligned with it so an empty response does not query a nonexistent
    # ``main`` branch and silently produce no commits.
    branch = input("Enter branch (default: master): ").strip() or "master"

    console.print(f"\nResolving anchor...")
    try:
        since_iso = resolve_anchor_to_date(repository, anchor)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)

    console.print(f"Fetching commits on '{branch}' since {since_iso}...")
    commits = list_commits_since(repository, since_iso, branch)
    if not commits:
        console.print("No commits found in that range.")
        return

    console.print(f"Found {len(commits)} commits. Fetching diffs...")
    enrich_with_diffs(repository, commits)

    qa_changelog, user_changelog, commit_count, commit_details = generate_changelog_from_commits(commits)
    console.print("\nQA Changelog:")
    console.print(Markdown(qa_changelog))
    console.print("\nUser-Facing Changelog:")
    console.print(Markdown(user_changelog))

    safe_anchor = sanitize_filename(anchor)
    label = f"since_{safe_anchor}_on_{sanitize_filename(branch)}"
    filepath = os.path.join("changelogs", f"commits_{label}.md")

    # save_changelog_with_details expects a tag_name + release_date; pass the anchor
    # and current time so the MDX <Update> block renders sensibly.
    save_changelog_with_details(
        filepath,
        f"Commits on {branch} since {anchor}",
        qa_changelog,
        user_changelog,
        commit_count,
        f"since-{anchor}",
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        commit_details,
    )

    console.print("\nWould you like to ask questions about the changes? (y/n)")
    if input().lower().strip() == 'y':
        interactive_qa_session(commit_details)


if __name__ == "__main__":
    main()
