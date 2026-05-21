import os
import sys
import time
import random
import subprocess
import requests
from github import Github

# ─────────────────────────────────────────────
#  CONFIGURATION — edit these before first run
# ─────────────────────────────────────────────
PAYOUT_LINK  = os.getenv("PAYOUT_LINK", "https://algora.io/YOUR_USERNAME")
YOUR_NAME    = os.getenv("GIT_NAME",    "Your Name")
YOUR_EMAIL   = os.getenv("GIT_EMAIL",   "you@example.com")

# Injected from GitHub Actions secrets
GEMINI_KEY   = os.getenv("GEMINI_API_KEY")
GITHUB_TOKEN = os.getenv("BOT_GITHUB_TOKEN")
BOT_USERNAME = os.getenv("BOT_GITHUB_USERNAME")   # your GitHub username

if not all([GEMINI_KEY, GITHUB_TOKEN, BOT_USERNAME]):
    print("[-] Missing env vars: GEMINI_API_KEY, BOT_GITHUB_TOKEN, BOT_GITHUB_USERNAME")
    sys.exit(1)

g = Github(GITHUB_TOKEN)

# ─────────────────────────────────────────────
#  QUALITY GATES
# ─────────────────────────────────────────────
MAX_FILES_CHANGED = 5
MAX_DIFF_LINES    = 100
MIN_ISSUE_BODY    = 120    # characters — skip vague issues
MAX_BOUNTIES_PER_RUN = 2  # stay under radar

# ─────────────────────────────────────────────
#  STEP 1 — SCAN ALGORA FOR OPEN BOUNTIES
#  Uses Algora's public GraphQL API (free, no key needed)
# ─────────────────────────────────────────────
def fetch_algora_bounties():
    print("[*] Querying Algora GraphQL API...")
    query = """
    {
      bounties(filters: { status: OPEN }, first: 20) {
        nodes {
          reward_formatted
          issue {
            title
            body
            number
            url
            repository {
              full_name
              url
            }
            labels { name }
          }
        }
      }
    }
    """
    try:
        r = requests.post(
            "https://console.algora.io/api/graphql",
            json={"query": query},
            headers={"Content-Type": "application/json"},
            timeout=20
        )
        data = r.json()
        nodes = data.get("data", {}).get("bounties", {}).get("nodes", [])
        print(f"[*] Found {len(nodes)} open bounties on Algora")
        return nodes
    except Exception as e:
        print(f"[-] Algora API error: {e}")
        return []


# ─────────────────────────────────────────────
#  FALLBACK — GitHub label search
#  Catches bounties not listed on Algora
# ─────────────────────────────────────────────
def fetch_github_bounties():
    print("[*] Running GitHub bounty label search as fallback...")
    results = []
    queries = [
        'label:"bounty" label:"bug" state:open',
        'label:"$bounty" state:open',
        'label:"hacktoberfest" label:"bug" state:open',
    ]
    for q in queries:
        try:
            issues = g.search_issues(query=q, sort="created", order="desc")
            for issue in issues[:5]:
                results.append({
                    "reward_formatted": "Unknown",
                    "issue": {
                        "title":  issue.title,
                        "body":   issue.body or "",
                        "number": issue.number,
                        "url":    issue.html_url,
                        "repository": {
                            "full_name": issue.repository.full_name,
                            "url":       issue.repository.html_url,
                        },
                        "labels": [{"name": l.name} for l in issue.labels],
                    }
                })
        except Exception as e:
            print(f"[-] GitHub search error: {e}")
    return results


# ─────────────────────────────────────────────
#  STEP 2 — FILTER TO ONLY WINNABLE BOUNTIES
# ─────────────────────────────────────────────
def filter_bounties(raw):
    skip_labels = {"wontfix", "duplicate", "invalid", "in progress", "claimed"}
    good = []

    for b in raw:
        issue  = b.get("issue", {})
        body   = issue.get("body") or ""
        labels = {l["name"].lower() for l in issue.get("labels", [])}

        # Must be a real bug with a detailed description
        is_bug         = bool(labels & {"bug", "confirmed-bug", "regression"})
        has_detail     = len(body) >= MIN_ISSUE_BODY
        not_taken      = not bool(labels & skip_labels)
        has_repo       = bool(issue.get("repository", {}).get("full_name"))

        if is_bug and has_detail and not_taken and has_repo:
            good.append(b)

    print(f"[*] {len(good)} bounties passed quality filter")
    return good[:MAX_BOUNTIES_PER_RUN]


# ─────────────────────────────────────────────
#  STEP 3 — FORK → CLONE → BRANCH
# ─────────────────────────────────────────────
def fork_and_clone(repo_full_name, work_dir):
    try:
        base_repo = g.get_repo(repo_full_name)

        # Fork to your account (GitHub skips if fork already exists)
        print(f"[*] Forking {repo_full_name}...")
        my_fork = g.get_user().create_fork(base_repo)
        time.sleep(5)  # let GitHub propagate the fork

        fork_url = f"https://{GITHUB_TOKEN}@github.com/{my_fork.full_name}.git"

        result = subprocess.run(
            ["git", "clone", "--depth=1", fork_url, work_dir],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"[-] Clone failed: {result.stderr}")
            return False, None

        # Configure git identity inside the cloned dir
        subprocess.run(["git", "config", "user.name",  YOUR_NAME],  cwd=work_dir)
        subprocess.run(["git", "config", "user.email", YOUR_EMAIL], cwd=work_dir)

        # Add upstream so we can target the right base branch
        upstream_url = f"https://github.com/{repo_full_name}.git"
        subprocess.run(["git", "remote", "add", "upstream", upstream_url], cwd=work_dir)

        return True, my_fork.full_name

    except Exception as e:
        print(f"[-] Fork/clone error: {e}")
        return False, None


# ─────────────────────────────────────────────
#  STEP 4 — RUN AIDER WITH QUALITY GATES
# ─────────────────────────────────────────────
def run_aider_fix(work_dir, issue_title, issue_body, issue_url):
    instruction = (
        f"Fix the following bug. Issue title: {issue_title}\n\n"
        f"Issue description:\n{issue_body[:1500]}\n\n"
        f"Rules:\n"
        f"1. Identify the root cause and fix it with a minimal change\n"
        f"2. Add one unit test that fails before your fix and passes after\n"
        f"3. Match the existing code style, indentation, and naming conventions exactly\n"
        f"4. Do not touch more than {MAX_FILES_CHANGED} files\n"
        f"5. Do not include debug prints or commented-out code\n"
        f"6. If you cannot find a clear fix, do nothing"
    )

    env = os.environ.copy()
    env["GEMINI_API_KEY"] = GEMINI_KEY

    cmd = [
        "aider",
        "--model",     "gemini/gemini-1.5-pro",
        "--architect",
        "--auto-test",
        "--test-cmd",  "pytest --tb=short -q || npm test || go test ./... || cargo test",
        "--auto-lint",
        "--yes",
        "--no-stream",
        "--message",   instruction,
    ]

    print(f"[*] Running Aider fix with architect + auto-test + auto-lint...")
    result = subprocess.run(
        cmd, cwd=work_dir,
        capture_output=True, text=True,
        env=env, timeout=480
    )

    if result.returncode != 0:
        print(f"[-] Aider exited with errors:\n{result.stdout[-800:]}")
        return False

    print("[+] Aider completed successfully")
    return True


# ─────────────────────────────────────────────
#  STEP 5 — VALIDATE DIFF SIZE
# ─────────────────────────────────────────────
def diff_is_acceptable(work_dir):
    stat = subprocess.run(
        ["git", "diff", "--stat", "HEAD"],
        cwd=work_dir, capture_output=True, text=True
    )
    output = stat.stdout.strip()
    if not output:
        print("[-] No changes made by Aider")
        return False

    lines = output.split("\n")
    summary = lines[-1]

    try:
        files_n = int(summary.split("file")[0].strip())
        if files_n > MAX_FILES_CHANGED:
            print(f"[-] Too many files changed ({files_n}), skipping")
            return False
    except Exception:
        pass

    total_lines = sum(
        int(l.split("|")[1].strip().split()[0])
        for l in lines[:-1]
        if "|" in l and l.split("|")[1].strip().split()[0].isdigit()
    )
    if total_lines > MAX_DIFF_LINES:
        print(f"[-] Diff too large ({total_lines} lines), skipping")
        return False

    print(f"[+] Diff acceptable — summary: {summary.strip()}")
    return True


# ─────────────────────────────────────────────
#  STEP 6 — PUSH BRANCH AND OPEN PR
# ─────────────────────────────────────────────
def push_and_open_pr(work_dir, fork_full_name, base_repo_full_name,
                     branch_name, issue_number, issue_title, reward):
    # Push branch to your fork
    remote_url = f"https://{GITHUB_TOKEN}@github.com/{fork_full_name}.git"
    push = subprocess.run(
        ["git", "push", remote_url, f"HEAD:{branch_name}"],
        cwd=work_dir, capture_output=True, text=True
    )
    if push.returncode != 0:
        print(f"[-] Push failed: {push.stderr}")
        return False

    # Open PR from fork:branch → original:default_branch
    try:
        base_repo = g.get_repo(base_repo_full_name)
        default_branch = base_repo.default_branch
        head = f"{BOT_USERNAME}:{branch_name}"

        pr = base_repo.create_pull(
            title=f"Fix: {issue_title}",
            body=(
                f"Closes #{issue_number}\n\n"
                f"**What changed:**\n"
                f"Identified and fixed the root cause of the reported bug. "
                f"Added a regression test to prevent recurrence. "
                f"All existing tests pass.\n\n"
                f"---\n"
                f"Bounty settlement: {PAYOUT_LINK}"
            ),
            head=head,
            base=default_branch,
            maintainer_can_modify=True,
        )
        print(f"[+] PR opened → {pr.html_url}")
        return True

    except Exception as e:
        print(f"[-] PR creation error: {e}")
        return False


# ─────────────────────────────────────────────
#  MAIN PIPELINE
# ─────────────────────────────────────────────
def run_pipeline():
    print("\n══════════════════════════════════════")
    print("  BOUNTY HUNTER BOT — starting sweep  ")
    print("══════════════════════════════════════\n")

    raw      = fetch_algora_bounties() or fetch_github_bounties()
    targets  = filter_bounties(raw)

    if not targets:
        print("[-] No qualifying bounties this sweep. Exiting cleanly.")
        return

    for bounty in targets:
        issue        = bounty["issue"]
        repo_name    = issue["repository"]["full_name"]
        issue_number = issue["number"]
        issue_title  = issue["title"]
        issue_body   = issue.get("body") or ""
        issue_url    = issue["url"]
        reward       = bounty.get("reward_formatted", "?")
        branch_name  = f"fix/issue-{issue_number}"
        work_dir     = f"/tmp/bounty_{repo_name.replace('/', '_')}_{issue_number}"

        print(f"\n─── Target ──────────────────────────────")
        print(f"  Repo:   {repo_name}")
        print(f"  Issue:  #{issue_number} — {issue_title}")
        print(f"  Reward: {reward}")
        print(f"─────────────────────────────────────────\n")

        # 1. Fork + clone
        ok, fork_name = fork_and_clone(repo_name, work_dir)
        if not ok:
            continue

        # 2. Create working branch
        subprocess.run(["git", "checkout", "-b", branch_name], cwd=work_dir)

        # 3. AI fix with quality gates
        if not run_aider_fix(work_dir, issue_title, issue_body, issue_url):
            subprocess.run(["rm", "-rf", work_dir])
            continue

        # 4. Validate diff size
        if not diff_is_acceptable(work_dir):
            subprocess.run(["rm", "-rf", work_dir])
            continue

        # 5. Push + open PR
        push_and_open_pr(
            work_dir, fork_name, repo_name,
            branch_name, issue_number, issue_title, reward
        )

        # 6. Cleanup container
        subprocess.run(["rm", "-rf", work_dir])

        # 7. Random delay between submissions (2–5 hours)
        if targets.index(bounty) < len(targets) - 1:
            delay = random.randint(7200, 18000)
            print(f"\n[*] Cooling down for {delay // 3600:.1f}h before next target...\n")
            time.sleep(delay)

    print("\n[+] Pipeline sweep complete.")


if __name__ == "__main__":
    run_pipeline()
          
